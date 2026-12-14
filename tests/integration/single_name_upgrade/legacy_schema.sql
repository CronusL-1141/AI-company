-- SQLite DDL produced by init_db() at 4fc1d5808d3b3c5e7e93b75c62df5d7c247831c5.

-- Only tables used by the fixture and their indexes are included.

PRAGMA user_version = 20260728;

CREATE TABLE "aiteam_schema" (id INTEGER PRIMARY KEY CHECK (id = 1), generation INTEGER NOT NULL, written_by TEXT NOT NULL);

CREATE TABLE projects (
	id VARCHAR(36) NOT NULL,
	name VARCHAR(200) NOT NULL,
	root_path VARCHAR(500) NOT NULL,
	description TEXT NOT NULL,
	config JSON NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	origin_node VARCHAR(64) DEFAULT '' NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (root_path)
);

CREATE TABLE tasks (
	id VARCHAR(36) NOT NULL,
	team_id VARCHAR(36),
	title VARCHAR(500) NOT NULL,
	description TEXT NOT NULL,
	status VARCHAR(20) NOT NULL,
	assigned_to VARCHAR(36),
	result TEXT,
	parent_id VARCHAR(36),
	project_id VARCHAR(36),
	depends_on JSON NOT NULL,
	depth INTEGER NOT NULL,
	"order" INTEGER NOT NULL,
	template_id VARCHAR(50),
	priority VARCHAR(20) NOT NULL,
	horizon VARCHAR(20) NOT NULL,
	tags JSON NOT NULL,
	config JSON NOT NULL,
	cc_task_id VARCHAR(64),
	created_at DATETIME NOT NULL,
	started_at DATETIME,
	completed_at DATETIME,
	origin_node VARCHAR(64) DEFAULT '' NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX ix_tasks_cc_task_id ON tasks (cc_task_id);

CREATE INDEX ix_tasks_status ON tasks (status);

CREATE INDEX ix_tasks_team_id ON tasks (team_id);

CREATE TABLE channel_session_identities (
	session_id VARCHAR(256) NOT NULL,
	harness VARCHAR(16) NOT NULL,
	project_id VARCHAR(36) NOT NULL,
	cwd TEXT NOT NULL,
	task_id VARCHAR(36),
	name_applied_at DATETIME,
	task_applied_at DATETIME,
	names_told_context VARCHAR(64),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (session_id)
);

CREATE INDEX ix_channel_identities_harness ON channel_session_identities (project_id, harness);

CREATE INDEX ix_channel_identities_task ON channel_session_identities (project_id, task_id);

CREATE TABLE channel_session_names (
	project_id VARCHAR(36) NOT NULL,
	name VARCHAR(64) NOT NULL,
	session_id VARCHAR(256) NOT NULL,
	kind VARCHAR(8) NOT NULL,
	since DATETIME NOT NULL,
	PRIMARY KEY (project_id, name)
);

CREATE UNIQUE INDEX uq_channel_names_session_kind ON channel_session_names (session_id, kind);

CREATE TABLE channel_identity_declarations (
	id VARCHAR(36) NOT NULL,
	session_id VARCHAR(256) NOT NULL,
	project_id VARCHAR(36) NOT NULL,
	call_id VARCHAR(200),
	want_name VARCHAR(1024),
	want_task VARCHAR(1024),
	want_project VARCHAR(1024) NOT NULL,
	state VARCHAR(16) NOT NULL,
	reason VARCHAR(32) NOT NULL,
	problem VARCHAR(32) NOT NULL,
	holder VARCHAR(64) NOT NULL,
	from_session_id VARCHAR(256),
	superseded VARCHAR(16) NOT NULL,
	started_at DATETIME,
	settled_at DATETIME,
	told_at DATETIME,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX ix_channel_declarations_untold ON channel_identity_declarations (session_id, told_at);

CREATE UNIQUE INDEX uq_channel_declarations_call ON channel_identity_declarations (session_id, call_id);

CREATE TABLE channel_messages (
	id VARCHAR(36) NOT NULL,
	channel VARCHAR(100) NOT NULL,
	sender VARCHAR(100) NOT NULL,
	content TEXT NOT NULL,
	mentions JSON NOT NULL,
	metadata JSON NOT NULL,
	project_id VARCHAR(36),
	created_at DATETIME NOT NULL,
	origin_node VARCHAR(64) DEFAULT '' NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX idx_channel_msgs_project_created ON channel_messages (project_id, created_at);

CREATE INDEX ix_channel_messages_channel ON channel_messages (channel);

CREATE TABLE channel_read_cursors (
	reader VARCHAR(100) NOT NULL,
	channel VARCHAR(100) NOT NULL,
	project_id VARCHAR(36) NOT NULL,
	last_read_at DATETIME NOT NULL,
	origin_node VARCHAR(64) DEFAULT '' NOT NULL,
	PRIMARY KEY (reader, channel, project_id)
);

CREATE TABLE notices (
	"key" VARCHAR(512) NOT NULL,
	catalog_id VARCHAR(64) NOT NULL,
	variant VARCHAR(64) NOT NULL,
	params JSON NOT NULL,
	project_id VARCHAR(64) NOT NULL,
	session_id VARCHAR(256) NOT NULL,
	host VARCHAR(16) NOT NULL,
	source VARCHAR(100) NOT NULL,
	status VARCHAR(20) NOT NULL,
	snoozed_until DATETIME,
	first_seen_at DATETIME NOT NULL,
	last_seen_at DATETIME NOT NULL,
	cleared_at DATETIME,
	PRIMARY KEY ("key")
);

CREATE INDEX ix_notices_status_catalog ON notices (status, catalog_id);

INSERT INTO aiteam_schema VALUES (1, 1, '1.18.2');
