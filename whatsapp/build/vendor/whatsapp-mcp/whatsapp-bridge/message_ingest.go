package main

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"fmt"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"go.mau.fi/whatsmeow"
	waProto "go.mau.fi/whatsmeow/binary/proto"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/reflect/protoreflect"
)

const refMessageIDColumn = "ref_message_id"

// ingestible is the row a WhatsApp message should become.
// Text and downloadable media keep their existing columns. Everything else
// still produces a row so a chat's stored history matches its last activity.
type ingestible struct {
	Content       string
	MediaType     string
	Filename      string
	URL           string
	MediaKey      []byte
	FileSHA256    []byte
	FileEncSHA256 []byte
	FileLength    uint64
	RefMessageID  string
	Event         *EventInfo
}

func migrateMessageStore(db *sql.DB) error {
	// ref_message_id records the message a reaction or poll vote points at.
	// ALTER is guarded so existing bridge databases pick the column up once.
	return ensureColumn(db, "messages", refMessageIDColumn, "TEXT")
}

func ensureColumn(db *sql.DB, table, column, definition string) error {
	rows, err := db.Query("PRAGMA table_info(" + table + ")")
	if err != nil {
		return err
	}

	exists := false
	for rows.Next() {
		var (
			cid     int
			name    string
			ctype   string
			notnull int
			dflt    sql.NullString
			pk      int
		)
		if err := rows.Scan(&cid, &name, &ctype, &notnull, &dflt, &pk); err != nil {
			rows.Close()
			return err
		}
		if name == column {
			exists = true
		}
	}
	scanErr := rows.Err()
	rows.Close()
	if scanErr != nil {
		return scanErr
	}
	if exists {
		return nil
	}

	_, err = db.Exec("ALTER TABLE " + table + " ADD COLUMN " + column + " " + definition)
	if err != nil && strings.Contains(strings.ToLower(err.Error()), "duplicate column") {
		return nil
	}
	return err
}

func (store *MessageStore) GetChatLastMessageTime(chatJID string) (time.Time, bool, error) {
	var last time.Time
	err := store.db.QueryRow("SELECT last_message_time FROM chats WHERE jid = ?", chatJID).Scan(&last)
	if err == sql.ErrNoRows {
		return time.Time{}, false, nil
	}
	if err != nil {
		return time.Time{}, false, err
	}
	return last, true, nil
}

// unwrapMessage peels the wrappers whatsmeow already unwraps on the live
// path, plus poll future-proof shells, so history sync sees the same payload.
func unwrapMessage(msg *waProto.Message) *waProto.Message {
	for i := 0; i < 8 && msg != nil; i++ {
		inner, wrapped := unwrapOnce(msg)
		if !wrapped {
			return msg
		}
		msg = inner
	}
	return msg
}

func unwrapOnce(msg *waProto.Message) (*waProto.Message, bool) {
	candidates := []func() *waProto.Message{
		func() *waProto.Message { return msg.GetDeviceSentMessage().GetMessage() },
		func() *waProto.Message { return msg.GetEphemeralMessage().GetMessage() },
		func() *waProto.Message { return msg.GetViewOnceMessage().GetMessage() },
		func() *waProto.Message { return msg.GetViewOnceMessageV2().GetMessage() },
		func() *waProto.Message { return msg.GetViewOnceMessageV2Extension().GetMessage() },
		func() *waProto.Message { return msg.GetLottieStickerMessage().GetMessage() },
		func() *waProto.Message { return msg.GetDocumentWithCaptionMessage().GetMessage() },
		func() *waProto.Message { return msg.GetEditedMessage().GetMessage() },
		func() *waProto.Message { return msg.GetBotInvokeMessage().GetMessage() },
		func() *waProto.Message { return msg.GetGroupMentionedMessage().GetMessage() },
		func() *waProto.Message { return msg.GetAssociatedChildMessage().GetMessage() },
		func() *waProto.Message { return msg.GetPollCreationMessageV4().GetMessage() },
		func() *waProto.Message { return msg.GetPollCreationOptionImageMessage().GetMessage() },
	}
	for _, get := range candidates {
		if inner := get(); inner != nil {
			return inner, true
		}
	}
	return msg, false
}

func ingestibleFromProto(msg *waProto.Message) ingestible {
	if msg == nil {
		return ingestible{}
	}
	unwrapped := unwrapMessage(msg)
	if unwrapped == nil {
		return ingestible{}
	}

	var out ingestible
	out.Content = extractTextContent(unwrapped)
	out.MediaType, out.Filename, out.URL, out.MediaKey, out.FileSHA256, out.FileEncSHA256, out.FileLength = extractMediaInfo(unwrapped)
	if ev, ok := extractEventInfo(unwrapped); ok {
		copied := ev
		out.Event = &copied
	}
	if out.Content == "" && out.MediaType == "" {
		if special, ok := classifyNonText(unwrapped); ok {
			out.Content = special.Content
			out.MediaType = special.MediaType
			out.RefMessageID = special.RefMessageID
		}
	}
	if out.Content == "" && out.MediaType == "" && out.Event != nil {
		out.Content = formatEventPlaceholder(*out.Event)
		out.MediaType = "event"
	}
	if out.Content == "" && out.MediaType == "" {
		out.Content = "[unsupported: " + messageTypeLabel(unwrapped) + "]"
		out.MediaType = "unsupported"
	}
	return out
}

type nonText struct {
	Content      string
	MediaType    string
	RefMessageID string
}

func classifyNonText(msg *waProto.Message) (nonText, bool) {
	if msg == nil {
		return nonText{}, false
	}
	if poll := pollCreation(msg); poll != nil {
		return nonText{Content: formatPoll(poll), MediaType: "poll"}, true
	}
	// V4 is a future-proof shell. unwrapMessage already stepped into it when
	// the inner message was present. A shell with no inner payload is still a poll.
	if msg.GetPollCreationMessageV4() != nil {
		return nonText{Content: "[poll]", MediaType: "poll"}, true
	}
	if vote := msg.GetPollUpdateMessage(); vote != nil {
		content, ref := formatPollVote(vote)
		return nonText{Content: content, MediaType: "poll_vote", RefMessageID: ref}, true
	}
	if reaction := msg.GetReactionMessage(); reaction != nil {
		content, ref := formatReaction(reaction)
		return nonText{Content: content, MediaType: "reaction", RefMessageID: ref}, true
	}
	if enc := msg.GetEncReactionMessage(); enc != nil {
		content, ref := formatEncReaction(enc)
		return nonText{Content: content, MediaType: "reaction", RefMessageID: ref}, true
	}
	if protocol := msg.GetProtocolMessage(); protocol != nil {
		return nonText{Content: formatProtocol(protocol), MediaType: "protocol"}, true
	}
	return nonText{}, false
}

// pollCreation returns the newest poll-creation payload set on msg.
// whatsmeow v0.0.0-20261017175727 exposes PollCreationMessage plus V2, V3,
// V5 and V6 as PollCreationMessage. V4 is a FutureProofMessage and is unwrapped
// before this runs.
func pollCreation(msg *waProto.Message) *waProto.PollCreationMessage {
	if msg == nil {
		return nil
	}
	candidates := []*waProto.PollCreationMessage{
		msg.GetPollCreationMessageV6(),
		msg.GetPollCreationMessageV5(),
		msg.GetPollCreationMessageV3(),
		msg.GetPollCreationMessageV2(),
		msg.GetPollCreationMessage(),
	}
	for _, candidate := range candidates {
		if candidate != nil {
			return candidate
		}
	}
	return nil
}

func formatPoll(poll *waProto.PollCreationMessage) string {
	if poll == nil {
		return "[poll]"
	}
	parts := make([]string, 0, 1+len(poll.GetOptions()))
	if name := strings.TrimSpace(poll.GetName()); name != "" {
		parts = append(parts, name)
	}
	for _, opt := range poll.GetOptions() {
		if opt == nil {
			continue
		}
		label := strings.TrimSpace(opt.GetOptionName())
		if label == "" {
			continue
		}
		parts = append(parts, label)
	}
	if len(parts) == 0 {
		return "[poll]"
	}
	return "[poll] " + strings.Join(parts, " | ")
}

// formatPollVote records that a vote happened. Decrypting the selected
// options needs the poll's message secret (whatsmeow Client.DecryptPollVote),
// which history sync and a bridge without that secret cannot do.
func formatPollVote(update *waProto.PollUpdateMessage) (string, string) {
	ref := ""
	if update != nil && update.GetPollCreationMessageKey() != nil {
		ref = update.GetPollCreationMessageKey().GetID()
	}
	if ref == "" {
		return "[poll_vote]", ""
	}
	return "[poll_vote for " + ref + "]", ref
}

func formatReaction(reaction *waProto.ReactionMessage) (string, string) {
	if reaction == nil {
		return "[reaction]", ""
	}
	ref := ""
	if reaction.GetKey() != nil {
		ref = reaction.GetKey().GetID()
	}
	emoji := reaction.GetText()
	switch {
	case emoji == "" && ref == "":
		return "[reaction removed]", ""
	case emoji == "":
		return "[reaction removed to " + ref + "]", ref
	case ref == "":
		return "[reaction " + emoji + "]", ""
	default:
		return "[reaction " + emoji + " to " + ref + "]", ref
	}
}

func formatEncReaction(reaction *waProto.EncReactionMessage) (string, string) {
	ref := ""
	if reaction != nil && reaction.GetTargetMessageKey() != nil {
		ref = reaction.GetTargetMessageKey().GetID()
	}
	if ref == "" {
		return "[reaction encrypted]", ""
	}
	return "[reaction encrypted to " + ref + "]", ref
}

func formatProtocol(protocol *waProto.ProtocolMessage) string {
	label := "UNKNOWN"
	if protocol != nil && protocol.Type != nil {
		label = protocol.Type.String()
	}
	return "[protocol: " + label + "]"
}

func formatEventPlaceholder(event EventInfo) string {
	name := strings.TrimSpace(event.Name)
	if name == "" {
		return "[event]"
	}
	return "[event] " + name
}

func messageTypeLabel(msg *waProto.Message) string {
	if msg == nil {
		return "empty"
	}
	fields := make([]string, 0, 4)
	msg.ProtoReflect().Range(func(fd protoreflect.FieldDescriptor, _ protoreflect.Value) bool {
		name := string(fd.Name())
		if name == "messageContextInfo" {
			return true
		}
		fields = append(fields, name)
		return true
	})
	if len(fields) == 0 {
		return "empty"
	}
	sort.Strings(fields)
	return fields[0]
}

// localMediaPath puts each message's file in its own directory. Image, video,
// and audio names are only the type plus the current second, so two attachments
// stored in one sync used to share a chat-level cache entry and downloadMedia
// returned the first file for both message IDs.
func localMediaPath(chatJID, messageID, filename, mediaType string) (dir, name, full string) {
	safeChat := strings.NewReplacer(":", "_", "/", "_", "\\", "_").Replace(strings.TrimSpace(chatJID))
	if safeChat == "" || safeChat == "." || safeChat == ".." {
		safeChat = "chat"
	}
	sum := sha256.Sum256([]byte(messageID))
	idToken := filesystemSafeToken(messageID)
	if idToken == "" {
		idToken = "msg"
	}
	dir = filepath.Join(storeDir(), safeChat, idToken+"_"+hex.EncodeToString(sum[:4]))
	name = sanitizeMediaFilename(filename, mediaType)
	full = filepath.Join(dir, name)
	return dir, name, full
}

func filesystemSafeToken(value string) string {
	value = strings.TrimSpace(value)
	var b strings.Builder
	for _, r := range value {
		switch {
		case r == '/' || r == '\\' || r == ':' || r < 32 || r == 127:
			b.WriteByte('_')
		default:
			b.WriteRune(r)
		}
	}
	out := strings.Trim(b.String(), ". ")
	if len(out) > 80 {
		out = out[:80]
	}
	return out
}

// historyMessageSender matches whatsmeow ParseWebMessage: the history envelope
// participant wins over the message key participant for incoming group rows.
func historyMessageSender(client *whatsmeow.Client, info *waProto.WebMessageInfo, chatUser string) (string, bool) {
	isFromMe := false
	if info != nil && info.Key != nil && info.Key.FromMe != nil {
		isFromMe = *info.Key.FromMe
	}
	if isFromMe {
		if client != nil && client.Store != nil && client.Store.ID != nil {
			return client.Store.ID.User, true
		}
		return "me", true
	}
	if info != nil {
		if participant := strings.TrimSpace(info.GetParticipant()); participant != "" {
			return participant, false
		}
		if info.Key != nil {
			if participant := strings.TrimSpace(info.Key.GetParticipant()); participant != "" {
				return participant, false
			}
		}
	}
	return chatUser, false
}

func hasPlainTextOrMedia(msg *waProto.Message) bool {
	if extractTextContent(msg) != "" {
		return true
	}
	if msg == nil {
		return false
	}
	return msg.GetImageMessage() != nil || msg.GetVideoMessage() != nil || msg.GetAudioMessage() != nil || msg.GetDocumentMessage() != nil
}

func historyStubPlaceholder(info *waProto.WebMessageInfo) (string, bool) {
	if info == nil || info.MessageStubType == nil {
		return "", false
	}
	return "[stub: " + info.GetMessageStubType().String() + "]", true
}

// historySyncClient is the slice of whatsmeow.Client on-demand backfill uses.
// Nil *types.MessageInfo panics inside BuildHistorySyncRequest, so callers
// always pass a non-nil anchor.
type historySyncClient interface {
	IsConnected() bool
	PairedDevice() bool
	BuildHistorySyncRequest(lastKnownMessageInfo *types.MessageInfo, count int) *waProto.Message
	SendPeerMessage(ctx context.Context, msg *waProto.Message) (whatsmeow.SendResponse, error)
}

type whatsmeowSyncClient struct {
	*whatsmeow.Client
}

func (c whatsmeowSyncClient) PairedDevice() bool {
	return c.Client != nil && c.Store != nil && c.Store.ID != nil
}

// onDemandHistoryAnchors lists cursors to try, most specific first.
// A stored message is the real on-demand cursor. With none, the chat's
// last_message_time is the cursor. The final anchor is an empty message id
// at now: BuildHistorySyncRequest dereferences its argument, and a timestamp
// of "now" asks for the messages immediately before the present. Unix epoch
// would ask for messages before 1970.
func onDemandHistoryAnchors(chat types.JID, stored *HistoryAnchor, last time.Time, hasLast bool, now time.Time) []*types.MessageInfo {
	group := chat.Server == types.GroupServer
	var anchors []*types.MessageInfo
	if stored != nil {
		anchors = append(anchors, &types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:     chat,
				IsFromMe: stored.IsFromMe,
				IsGroup:  group,
			},
			ID:        types.MessageID(stored.ID),
			Timestamp: stored.Timestamp,
		})
	}
	anchors = append(anchors, fallbackHistoryAnchors(chat, group, last, hasLast, now)...)
	return anchors
}

func fallbackHistoryAnchors(chat types.JID, group bool, last time.Time, hasLast bool, now time.Time) []*types.MessageInfo {
	var anchors []*types.MessageInfo
	if hasLast && !last.IsZero() {
		anchors = append(anchors, &types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:    chat,
				IsGroup: group,
			},
			Timestamp: last,
		})
	}
	if now.IsZero() {
		now = time.Unix(0, 0).UTC()
	}
	anchors = append(anchors, &types.MessageInfo{
		MessageSource: types.MessageSource{
			Chat:    chat,
			IsGroup: group,
		},
		Timestamp: now,
	})
	return anchors
}

func requestOnDemandHistory(client historySyncClient, messageStore *MessageStore, chatJID string, count int, now time.Time) (bool, string, int) {
	if client == nil {
		return false, "Client is not initialized", 0
	}
	if !client.IsConnected() {
		return false, "Client is not connected to WhatsApp", 0
	}
	if !client.PairedDevice() {
		return false, "Client is not logged in", 0
	}
	if count <= 0 {
		count = 50
	}
	if count > 200 {
		count = 200
	}

	chat, err := types.ParseJID(strings.TrimSpace(chatJID))
	if err != nil {
		return false, fmt.Sprintf("Error parsing chat JID: %v", err), 0
	}

	stored, err := messageStore.GetOldestMessageAnchor(chat.String())
	if err != nil {
		return false, fmt.Sprintf("Failed to find history anchor: %v", err), 0
	}
	last, hasLast, err := messageStore.GetChatLastMessageTime(chat.String())
	if err != nil {
		return false, fmt.Sprintf("Failed to read chat last_message_time: %v", err), 0
	}

	var historyMsg *waProto.Message
	for _, anchor := range onDemandHistoryAnchors(chat, stored, last, hasLast, now) {
		if anchor == nil {
			continue
		}
		historyMsg = client.BuildHistorySyncRequest(anchor, count)
		if historyMsg != nil {
			break
		}
	}
	if historyMsg == nil {
		return false, "Failed to build on-demand history sync request: no stored-message anchor, chat last_message_time, or empty anchor was accepted", 0
	}

	if _, err := client.SendPeerMessage(context.Background(), historyMsg); err != nil {
		return false, fmt.Sprintf("Failed to request on-demand history sync: %v", err), 0
	}

	return true, "Requested on-demand history sync. New event cards will be stored if WhatsApp returns them in history sync.", count
}
