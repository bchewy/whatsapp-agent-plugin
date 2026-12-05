package main

import (
	"context"
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	_ "github.com/mattn/go-sqlite3"
	"go.mau.fi/whatsmeow"
	waProto "go.mau.fi/whatsmeow/binary/proto"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/proto"
)

const (
	fakeDM    = "chat-a@s.whatsapp.net"
	fakeGroup = "group-a@g.us"
	fakeUser  = "user-a"
)

func openTestStore(t *testing.T) *MessageStore {
	t.Helper()
	t.Setenv("WHATSAPP_MCP_STORE_DIR", t.TempDir())
	t.Setenv("WHATSAPP_MCP_DEBUG_CONTENT", "0")
	store, err := NewMessageStore()
	if err != nil {
		t.Fatalf("NewMessageStore: %v", err)
	}
	t.Cleanup(func() { store.Close() })
	return store
}

type captureLogger struct {
	infos []string
}

func (c *captureLogger) Errorf(string, ...any) {}
func (c *captureLogger) Warnf(string, ...any)  {}
func (c *captureLogger) Debugf(string, ...any) {}
func (c *captureLogger) Infof(format string, args ...any) {
	c.infos = append(c.infos, fmt.Sprintf(format, args...))
}
func (c *captureLogger) Sub(string) waLog.Logger { return c }

func (c *captureLogger) joined() string { return strings.Join(c.infos, "\n") }

func samplePoll() *waProto.PollCreationMessage {
	return &waProto.PollCreationMessage{
		Name: proto.String("Question?"),
		Options: []*waProto.PollCreationMessage_Option{
			{OptionName: proto.String("opt1")},
			{OptionName: proto.String("opt2")},
		},
	}
}

func deliver(t *testing.T, store *MessageStore, chat, id string, message *waProto.Message, logger waLog.Logger) {
	t.Helper()
	if logger == nil {
		logger = waLog.Noop
	}
	parsed, err := types.ParseJID(chat)
	if err != nil {
		t.Fatalf("parse jid: %v", err)
	}
	handleMessage(nil, store, &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:     parsed,
				Sender:   types.JID{User: fakeUser, Server: types.DefaultUserServer},
				IsFromMe: false,
				IsGroup:  parsed.Server == types.GroupServer,
			},
			ID:        types.MessageID(id),
			Timestamp: time.Unix(1_700_000_100, 0).UTC(),
		},
		Message: message,
	}, logger)
}

type storedRow struct {
	content   string
	mediaType string
	ref       sql.NullString
}

func mustRow(t *testing.T, store *MessageStore, id, chat string) storedRow {
	t.Helper()
	var row storedRow
	err := store.db.QueryRow(
		`SELECT content, media_type, ref_message_id FROM messages WHERE id = ? AND chat_jid = ?`,
		id, chat,
	).Scan(&row.content, &row.mediaType, &row.ref)
	if err != nil {
		t.Fatalf("read %s: %v", id, err)
	}
	return row
}

func countMessages(t *testing.T, store *MessageStore, chat string) int {
	t.Helper()
	var n int
	if err := store.db.QueryRow(`SELECT COUNT(*) FROM messages WHERE chat_jid = ?`, chat).Scan(&n); err != nil {
		t.Fatalf("count: %v", err)
	}
	return n
}

func TestPollCreationStoredWithQuestionAndOptions(t *testing.T) {
	store := openTestStore(t)
	logs := &captureLogger{}
	deliver(t, store, fakeDM, "POLL1", &waProto.Message{PollCreationMessage: samplePoll()}, logs)

	row := mustRow(t, store, "POLL1", fakeDM)
	if row.content != "[poll] Question? | opt1 | opt2" {
		t.Fatalf("content %q", row.content)
	}
	if row.mediaType != "poll" {
		t.Fatalf("media_type %q", row.mediaType)
	}
	joined := logs.joined()
	if !strings.Contains(joined, "pollCreationMessage") {
		t.Fatalf("live log missing poll shape: %q", joined)
	}
	if strings.Contains(joined, "Question?") || strings.Contains(joined, "opt1") {
		t.Fatalf("live log included poll content: %q", joined)
	}
}

func TestPollCreationVersions(t *testing.T) {
	poll := samplePoll()
	wrappedV4 := &waProto.Message{
		PollCreationMessageV4: &waProto.FutureProofMessage{
			Message: &waProto.Message{PollCreationMessage: poll},
		},
	}
	cases := []struct {
		name string
		msg  *waProto.Message
	}{
		{"v1", &waProto.Message{PollCreationMessage: poll}},
		{"v2", &waProto.Message{PollCreationMessageV2: poll}},
		{"v3", &waProto.Message{PollCreationMessageV3: poll}},
		{"v4", wrappedV4},
		{"v5", &waProto.Message{PollCreationMessageV5: poll}},
		{"v6", &waProto.Message{PollCreationMessageV6: poll}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := ingestibleFromProto(tc.msg)
			if got.MediaType != "poll" {
				t.Fatalf("media_type %q", got.MediaType)
			}
			if got.Content != "[poll] Question? | opt1 | opt2" {
				t.Fatalf("content %q", got.Content)
			}
		})
	}

	emptyV4 := ingestibleFromProto(&waProto.Message{
		PollCreationMessageV4: &waProto.FutureProofMessage{},
	})
	if emptyV4.MediaType != "poll" || emptyV4.Content != "[poll]" {
		t.Fatalf("empty v4 poll: %+v", emptyV4)
	}
}

func TestPollVoteStoredReferencingPoll(t *testing.T) {
	store := openTestStore(t)
	deliver(t, store, fakeDM, "POLL1", &waProto.Message{PollCreationMessageV3: samplePoll()}, nil)
	deliver(t, store, fakeDM, "VOTE1", &waProto.Message{
		PollUpdateMessage: &waProto.PollUpdateMessage{
			PollCreationMessageKey: &waProto.MessageKey{ID: proto.String("POLL1")},
		},
	}, nil)

	row := mustRow(t, store, "VOTE1", fakeDM)
	if row.mediaType != "poll_vote" {
		t.Fatalf("media_type %q", row.mediaType)
	}
	if row.content != "[poll_vote for POLL1]" {
		t.Fatalf("content %q", row.content)
	}
	if !row.ref.Valid || row.ref.String != "POLL1" {
		t.Fatalf("ref %+v", row.ref)
	}
	if countMessages(t, store, fakeDM) != 2 {
		t.Fatalf("expected poll and vote rows, got %d", countMessages(t, store, fakeDM))
	}
}

func TestReactionPlaceholderAndLiveShapeLog(t *testing.T) {
	store := openTestStore(t)
	logs := &captureLogger{}
	deliver(t, store, fakeDM, "REACT1", &waProto.Message{
		ReactionMessage: &waProto.ReactionMessage{
			Key:  &waProto.MessageKey{ID: proto.String("TARGET1")},
			Text: proto.String("❤"),
		},
	}, logs)

	row := mustRow(t, store, "REACT1", fakeDM)
	if row.mediaType != "reaction" {
		t.Fatalf("media_type %q", row.mediaType)
	}
	if row.content != "[reaction ❤ to TARGET1]" {
		t.Fatalf("content %q", row.content)
	}
	if !row.ref.Valid || row.ref.String != "TARGET1" {
		t.Fatalf("ref %+v", row.ref)
	}
	joined := logs.joined()
	if !strings.Contains(joined, "id=REACT1") || !strings.Contains(joined, "reactionMessage") {
		t.Fatalf("live log missing reaction shape: %q", joined)
	}
	if strings.Contains(joined, "❤") || strings.Contains(joined, fakeUser) {
		t.Fatalf("live log leaked content or sender: %q", joined)
	}
}

func TestProtocolAndUnknownPlaceholders(t *testing.T) {
	store := openTestStore(t)
	logs := &captureLogger{}
	edit := waProto.ProtocolMessage_MESSAGE_EDIT
	deliver(t, store, fakeDM, "EDIT1", &waProto.Message{
		ProtocolMessage: &waProto.ProtocolMessage{Type: &edit},
	}, nil)
	deliver(t, store, fakeDM, "STICK1", &waProto.Message{
		StickerMessage: &waProto.StickerMessage{},
	}, logs)

	protocol := mustRow(t, store, "EDIT1", fakeDM)
	if protocol.mediaType != "protocol" || protocol.content != "[protocol: MESSAGE_EDIT]" {
		t.Fatalf("protocol row %+v", protocol)
	}
	unknown := mustRow(t, store, "STICK1", fakeDM)
	if unknown.mediaType != "unsupported" || unknown.content != "[unsupported: stickerMessage]" {
		t.Fatalf("unknown row %+v", unknown)
	}
	joined := logs.joined()
	if !strings.Contains(joined, "stickerMessage") {
		t.Fatalf("live log missing sticker shape: %q", joined)
	}
}

func TestRedeliveryDoesNotDuplicate(t *testing.T) {
	store := openTestStore(t)
	msg := &waProto.Message{PollCreationMessageV2: samplePoll()}
	deliver(t, store, fakeDM, "POLL1", msg, nil)
	deliver(t, store, fakeDM, "POLL1", msg, nil)
	if got := countMessages(t, store, fakeDM); got != 1 {
		t.Fatalf("re-delivery stored %d rows", got)
	}
	row := mustRow(t, store, "POLL1", fakeDM)
	if row.content != "[poll] Question? | opt1 | opt2" || row.mediaType != "poll" {
		t.Fatalf("row changed on re-delivery: %+v", row)
	}
}

func TestTextMessageStillStored(t *testing.T) {
	store := openTestStore(t)
	logs := &captureLogger{}
	deliver(t, store, fakeDM, "TEXT1", &waProto.Message{Conversation: proto.String("hello")}, logs)
	row := mustRow(t, store, "TEXT1", fakeDM)
	if row.content != "hello" || row.mediaType != "" {
		t.Fatalf("text row %+v", row)
	}
	if strings.Contains(logs.joined(), "Live message metadata") {
		t.Fatalf("plain text was logged as a skipped message: %q", logs.joined())
	}
}

func TestHistorySyncStoresPollAndGroupStub(t *testing.T) {
	store := openTestStore(t)
	logs := &captureLogger{}
	pollTS := uint64(1_700_000_300)
	stubTS := uint64(1_700_000_200)
	stubType := waProto.WebMessageInfo_GROUP_CREATE
	handleHistorySync(nil, store, &events.HistorySync{
		Data: &waProto.HistorySync{
			Conversations: []*waProto.Conversation{{
				ID: proto.String(fakeGroup),
				Messages: []*waProto.HistorySyncMsg{
					{Message: &waProto.WebMessageInfo{
						Key: &waProto.MessageKey{
							RemoteJID: proto.String(fakeGroup),
							FromMe:    proto.Bool(false),
							ID:        proto.String("POLL-H"),
						},
						MessageTimestamp: proto.Uint64(pollTS),
						Message:          &waProto.Message{PollCreationMessageV2: samplePoll()},
					}},
					{Message: &waProto.WebMessageInfo{
						Key: &waProto.MessageKey{
							RemoteJID: proto.String(fakeGroup),
							FromMe:    proto.Bool(false),
							ID:        proto.String("STUB1"),
						},
						MessageTimestamp: proto.Uint64(stubTS),
						MessageStubType:  &stubType,
					}},
				},
			}},
		},
	}, logs)

	poll := mustRow(t, store, "POLL-H", fakeGroup)
	if poll.mediaType != "poll" || poll.content != "[poll] Question? | opt1 | opt2" {
		t.Fatalf("history poll %+v", poll)
	}
	stub := mustRow(t, store, "STUB1", fakeGroup)
	if stub.mediaType != "stub" || stub.content != "[stub: GROUP_CREATE]" {
		t.Fatalf("history stub %+v", stub)
	}
	if countMessages(t, store, fakeGroup) != 2 {
		t.Fatalf("history stored %d rows", countMessages(t, store, fakeGroup))
	}
	joined := logs.joined()
	if strings.Contains(joined, "Question?") || strings.Contains(joined, "opt2") {
		t.Fatalf("history log included poll content: %q", joined)
	}
}

func TestMigrateExistingDBAddsRefMessageID(t *testing.T) {
	dir := t.TempDir()
	dsn := fmt.Sprintf("file:%s?_foreign_keys=on", filepath.Join(dir, "messages.db"))
	db, err := sql.Open("sqlite3", dsn)
	if err != nil {
		t.Fatalf("open: %v", err)
	}
	_, err = db.Exec(`
		CREATE TABLE chats (
			jid TEXT PRIMARY KEY,
			name TEXT,
			last_message_time TIMESTAMP
		);
		CREATE TABLE messages (
			id TEXT,
			chat_jid TEXT,
			sender TEXT,
			content TEXT,
			timestamp TIMESTAMP,
			is_from_me BOOLEAN,
			media_type TEXT,
			filename TEXT,
			url TEXT,
			media_key BLOB,
			file_sha256 BLOB,
			file_enc_sha256 BLOB,
			file_length INTEGER,
			PRIMARY KEY (id, chat_jid),
			FOREIGN KEY (chat_jid) REFERENCES chats(jid)
		);
	`)
	if err != nil {
		t.Fatalf("schema: %v", err)
	}
	when := time.Unix(1_700_000_000, 0).UTC()
	if _, err := db.Exec(`INSERT INTO chats (jid, name, last_message_time) VALUES (?, ?, ?)`, fakeDM, "Chat A", when); err != nil {
		t.Fatalf("chat: %v", err)
	}
	if _, err := db.Exec(
		`INSERT INTO messages (id, chat_jid, sender, content, timestamp, is_from_me, media_type) VALUES (?, ?, ?, ?, ?, ?, ?)`,
		"OLD1", fakeDM, fakeUser, "hello", when, false, "",
	); err != nil {
		t.Fatalf("message: %v", err)
	}
	if columnExists(t, db, "messages", refMessageIDColumn) {
		t.Fatal("fixture already has ref_message_id")
	}
	if err := db.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}

	t.Setenv("WHATSAPP_MCP_STORE_DIR", dir)
	store, err := NewMessageStore()
	if err != nil {
		t.Fatalf("migrate: %v", err)
	}
	defer store.Close()

	if !columnExists(t, store.db, "messages", refMessageIDColumn) {
		t.Fatal("migration did not add ref_message_id")
	}
	var content string
	var ref sql.NullString
	if err := store.db.QueryRow(`SELECT content, ref_message_id FROM messages WHERE id = ?`, "OLD1").Scan(&content, &ref); err != nil {
		t.Fatalf("old row: %v", err)
	}
	if content != "hello" {
		t.Fatalf("old content %q", content)
	}
	if ref.Valid {
		t.Fatalf("old ref should be NULL, got %q", ref.String)
	}

	// Idempotent on a database that already has the column.
	if err := migrateMessageStore(store.db); err != nil {
		t.Fatalf("second migrate: %v", err)
	}
	if countMessages(t, store, fakeDM) != 1 {
		t.Fatalf("migration duplicated rows: %d", countMessages(t, store, fakeDM))
	}
}

func columnExists(t *testing.T, db *sql.DB, table, column string) bool {
	t.Helper()
	rows, err := db.Query("PRAGMA table_info(" + table + ")")
	if err != nil {
		t.Fatalf("pragma: %v", err)
	}
	defer rows.Close()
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
			t.Fatalf("scan pragma: %v", err)
		}
		if name == column {
			return true
		}
	}
	if err := rows.Err(); err != nil {
		t.Fatalf("pragma rows: %v", err)
	}
	return false
}

type fakeHistorySync struct {
	connected bool
	paired    bool
	reject    func(*types.MessageInfo) bool
	built     []*types.MessageInfo
	sent      int
}

func (f *fakeHistorySync) IsConnected() bool  { return f.connected }
func (f *fakeHistorySync) PairedDevice() bool { return f.paired }
func (f *fakeHistorySync) BuildHistorySyncRequest(info *types.MessageInfo, count int) *waProto.Message {
	if info == nil {
		f.built = append(f.built, nil)
		return nil
	}
	copied := *info
	f.built = append(f.built, &copied)
	if f.reject != nil && f.reject(info) {
		return nil
	}
	return &waProto.Message{Conversation: proto.String("ondemand")}
}
func (f *fakeHistorySync) SendPeerMessage(context.Context, *waProto.Message) (whatsmeow.SendResponse, error) {
	f.sent++
	return whatsmeow.SendResponse{}, nil
}

func readyFake() *fakeHistorySync {
	return &fakeHistorySync{connected: true, paired: true}
}

func TestBackfillUsesLastMessageTimeWhenChatHasNoMessages(t *testing.T) {
	store := openTestStore(t)
	last := time.Unix(1_700_000_500, 0).UTC()
	if err := store.StoreChat(fakeGroup, "Group A", last); err != nil {
		t.Fatalf("store chat: %v", err)
	}
	fake := readyFake()
	ok, message, count := requestOnDemandHistory(fake, store, fakeGroup, 50, time.Unix(1_800_000_000, 0).UTC())
	if !ok {
		t.Fatalf("backfill failed: %s", message)
	}
	if count != 50 || fake.sent != 1 {
		t.Fatalf("count=%d sent=%d message=%s", count, fake.sent, message)
	}
	if len(fake.built) != 1 {
		t.Fatalf("built %d anchors", len(fake.built))
	}
	if fake.built[0].ID != "" {
		t.Fatalf("last_message_time anchor should not invent a message id, got %q", fake.built[0].ID)
	}
	if !fake.built[0].Timestamp.Equal(last) {
		t.Fatalf("anchor time %s, want %s", fake.built[0].Timestamp, last)
	}
	if !fake.built[0].IsGroup {
		t.Fatal("group chat anchor was not marked as a group")
	}
}

func TestBackfillFallsBackToEmptyAnchor(t *testing.T) {
	store := openTestStore(t)
	last := time.Unix(1_700_000_500, 0).UTC()
	now := time.Unix(1_800_000_000, 0).UTC()
	if err := store.StoreChat(fakeDM, "Chat A", last); err != nil {
		t.Fatalf("store chat: %v", err)
	}
	fake := readyFake()
	fake.reject = func(info *types.MessageInfo) bool {
		return info.Timestamp.Equal(last)
	}
	ok, message, _ := requestOnDemandHistory(fake, store, fakeDM, 10, now)
	if !ok {
		t.Fatalf("empty anchor fallback failed: %s", message)
	}
	if fake.sent != 1 || len(fake.built) != 2 {
		t.Fatalf("built %d sent %d", len(fake.built), fake.sent)
	}
	if !fake.built[1].Timestamp.Equal(now) || fake.built[1].ID != "" {
		t.Fatalf("empty anchor %+v", fake.built[1])
	}
}

func TestBackfillEmptyAnchorWhenChatRowMissing(t *testing.T) {
	store := openTestStore(t)
	now := time.Unix(1_800_000_000, 0).UTC()
	fake := readyFake()
	ok, message, _ := requestOnDemandHistory(fake, store, fakeDM, 0, now)
	if !ok {
		t.Fatalf("backfill failed: %s", message)
	}
	if len(fake.built) != 1 || fake.sent != 1 {
		t.Fatalf("built %d sent %d", len(fake.built), fake.sent)
	}
	if fake.built[0].ID != "" || !fake.built[0].Timestamp.Equal(now) {
		t.Fatalf("anchor %+v", fake.built[0])
	}
	if message == "" {
		t.Fatal("expected a success message")
	}
}

func TestBackfillErrorsWhenNoAnchorIsAccepted(t *testing.T) {
	store := openTestStore(t)
	last := time.Unix(1_700_000_500, 0).UTC()
	if err := store.StoreChat(fakeDM, "Chat A", last); err != nil {
		t.Fatalf("store chat: %v", err)
	}
	fake := readyFake()
	fake.reject = func(*types.MessageInfo) bool { return true }
	ok, message, count := requestOnDemandHistory(fake, store, fakeDM, 50, time.Unix(1_800_000_000, 0).UTC())
	if ok || count != 0 || fake.sent != 0 {
		t.Fatalf("expected failure without send, ok=%t count=%d sent=%d message=%s", ok, count, fake.sent, message)
	}
	if !strings.Contains(message, "last_message_time") || !strings.Contains(message, "empty anchor") {
		t.Fatalf("error %q", message)
	}
}

func TestHistoryPollUsesEnvelopeParticipant(t *testing.T) {
	store := openTestStore(t)
	participant := "user-alice@s.whatsapp.net"
	keyParticipant := "user-bob@s.whatsapp.net"
	ts := uint64(1_700_000_300)
	handleHistorySync(nil, store, &events.HistorySync{
		Data: &waProto.HistorySync{
			Conversations: []*waProto.Conversation{{
				ID: proto.String(fakeGroup),
				Messages: []*waProto.HistorySyncMsg{{
					Message: &waProto.WebMessageInfo{
						Key: &waProto.MessageKey{
							RemoteJID:   proto.String(fakeGroup),
							FromMe:      proto.Bool(false),
							ID:          proto.String("POLL-P"),
							Participant: proto.String(keyParticipant),
						},
						Participant:      proto.String(participant),
						MessageTimestamp: proto.Uint64(ts),
						Message:          &waProto.Message{PollCreationMessage: samplePoll()},
					},
				}},
			}},
		},
	}, waLog.Noop)

	var sender string
	if err := store.db.QueryRow(`SELECT sender FROM messages WHERE id = ? AND chat_jid = ?`, "POLL-P", fakeGroup).Scan(&sender); err != nil {
		t.Fatalf("read sender: %v", err)
	}
	if sender != participant {
		t.Fatalf("sender %q, envelope participant %q", sender, participant)
	}
}

func TestHistoryMessageSenderPrecedence(t *testing.T) {
	envelope := "user-alice@s.whatsapp.net"
	key := "user-bob@s.whatsapp.net"
	info := &waProto.WebMessageInfo{
		Participant: proto.String(envelope),
		Key: &waProto.MessageKey{
			FromMe:      proto.Bool(false),
			Participant: proto.String(key),
		},
	}
	sender, fromMe := historyMessageSender(nil, info, "group-a")
	if fromMe || sender != envelope {
		t.Fatalf("envelope sender %q fromMe %t", sender, fromMe)
	}
	info.Participant = nil
	sender, fromMe = historyMessageSender(nil, info, "group-a")
	if fromMe || sender != key {
		t.Fatalf("key sender %q fromMe %t", sender, fromMe)
	}
	info.Key.Participant = nil
	sender, _ = historyMessageSender(nil, info, "group-a")
	if sender != "group-a" {
		t.Fatalf("fallback sender %q", sender)
	}
	info.Key.FromMe = proto.Bool(true)
	sender, fromMe = historyMessageSender(nil, info, "group-a")
	if !fromMe || sender != "me" {
		t.Fatalf("from-me sender %q fromMe %t", sender, fromMe)
	}
}

func TestSameFilenameDownloadsStaySeparate(t *testing.T) {
	store := openTestStore(t)
	when := time.Unix(1_700_000_100, 0).UTC()
	if err := store.StoreChat(fakeDM, "Chat A", when); err != nil {
		t.Fatalf("store chat: %v", err)
	}
	filename := "image_20260102_150405.jpg"
	ids := []string{"MSG-A", "MSG-B"}
	for _, id := range ids {
		if err := store.StoreMessage(id, fakeDM, fakeUser, "", when, false, "image", filename, "https://example.invalid/"+id, []byte{1}, []byte{2}, []byte{3}, 4, ""); err != nil {
			t.Fatalf("store %s: %v", id, err)
		}
		dir, name, full := localMediaPath(fakeDM, id, filename, "image")
		if name != filename {
			t.Fatalf("display name %q", name)
		}
		if err := os.MkdirAll(dir, 0700); err != nil {
			t.Fatalf("mkdir: %v", err)
		}
		if err := os.WriteFile(full, []byte(id), 0600); err != nil {
			t.Fatalf("write: %v", err)
		}
	}
	pathA, pathB := "", ""
	for _, id := range ids {
		_, _, _, path, err := downloadMedia(nil, store, id, fakeDM)
		if err != nil {
			t.Fatalf("download %s: %v", id, err)
		}
		body, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("read %s: %v", id, err)
		}
		if string(body) != id {
			t.Fatalf("message %s returned %q from %s", id, body, path)
		}
		if id == "MSG-A" {
			pathA = path
		} else {
			pathB = path
		}
	}
	if pathA == pathB {
		t.Fatalf("same-name attachments resolved to one file: %s", pathA)
	}

	_, _, escaped := localMediaPath(fakeDM, "../MSG-A", filename, "image")
	rel, err := filepath.Rel(storeDir(), escaped)
	if err != nil {
		t.Fatalf("rel: %v", err)
	}
	if strings.HasPrefix(rel, "..") {
		t.Fatalf("message id escaped the store dir: %s", escaped)
	}
}

func TestBackfillPrefersStoredMessageOverChatTimestamp(t *testing.T) {
	store := openTestStore(t)
	messageTime := time.Unix(1_700_000_100, 0).UTC()
	last := time.Unix(1_700_000_900, 0).UTC()
	if err := store.StoreChat(fakeDM, "Chat A", last); err != nil {
		t.Fatalf("store chat: %v", err)
	}
	if err := store.StoreMessage("MSG1", fakeDM, fakeUser, "hello", messageTime, true, "", "", "", nil, nil, nil, 0, ""); err != nil {
		t.Fatalf("store message: %v", err)
	}
	fake := readyFake()
	ok, message, _ := requestOnDemandHistory(fake, store, fakeDM, 50, time.Unix(1_800_000_000, 0).UTC())
	if !ok {
		t.Fatalf("backfill failed: %s", message)
	}
	if len(fake.built) != 1 || fake.sent != 1 {
		t.Fatalf("built %d sent %d", len(fake.built), fake.sent)
	}
	if string(fake.built[0].ID) != "MSG1" || !fake.built[0].IsFromMe {
		t.Fatalf("anchor id=%s fromMe=%t", fake.built[0].ID, fake.built[0].IsFromMe)
	}
	if !fake.built[0].Timestamp.Equal(messageTime) {
		t.Fatalf("anchor time %s", fake.built[0].Timestamp)
	}
}
