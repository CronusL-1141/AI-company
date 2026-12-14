-- 合成项目、任务、会话、信件。这个项目路径不对应本机项目。
INSERT INTO projects (id, name, root_path, description, config, created_at, updated_at)
VALUES ('00000000-0000-4000-8000-000000000001', 'upgrade-fixture', '/fixture/upgrade',
        '', '{}', '2024-07-01 00:00:00.000000', '2024-07-01 00:00:00.000000');

INSERT INTO tasks (id, project_id, title, description, status, depends_on,
                   depth, "order", priority, horizon, tags, config, created_at)
SELECT '1234abcd-0000-4000-8000-000000000001', id, 'Check upgrade', '', 'running',
       '[]', 0, 0, 'medium', 'short', '[]', '{}', '2024-07-01 00:00:00.000000'
FROM projects;

-- 甲同时拥有默认名、自取名、任务名。乙是 Codex。丙与甲同宿主，能看到相同的共享名未读。
WITH identities(session_id, harness, task_id, name_at, task_at) AS (
    VALUES ('upgrade-cc-a', 'claude-code', '1234abcd-0000-4000-8000-000000000001',
            '2024-07-01 00:02:00.000000', '2024-07-01 00:03:00.000000'),
           ('upgrade-codex-b', 'codex', NULL, NULL, NULL),
           ('upgrade-cc-c', 'claude-code', NULL, NULL, NULL)
)
INSERT INTO channel_session_identities
    (session_id, harness, project_id, cwd, task_id, name_applied_at, task_applied_at,
     names_told_context, created_at, updated_at)
SELECT session_id, harness, projects.id, root_path, task_id, name_at, task_at,
       'seen-before-upgrade', '2024-07-01 00:01:00.000000', '2024-07-01 00:03:00.000000'
FROM identities CROSS JOIN projects;

WITH names(name, session_id, kind, since) AS (
    VALUES ('cc-upgrade-a000', 'upgrade-cc-a', 'base', '2024-07-01 00:01:00.000000'),
           ('upgrade-review', 'upgrade-cc-a', 'declared', '2024-07-01 00:02:00.000000'),
           ('codex-upgrade-b000', 'upgrade-codex-b', 'base', '2024-07-01 00:01:00.000000'),
           ('cc-upgrade-c000', 'upgrade-cc-c', 'base', '2024-07-01 00:01:00.000000')
)
INSERT INTO channel_session_names (project_id, name, session_id, kind, since)
SELECT projects.id, names.name, session_id, kind, since FROM names CROSS JOIN projects;

-- 甲有 4 条未读，乙有 2 条，丙只有 1 条共享名未读。另有 1 条从未被持有的自由名字。
WITH messages(id, channel, content, mentions, sent_at) AS (
    VALUES ('00000000-0000-4000-8001-000000000001', 'team:up-names', 'already read default',
            '["cc-upgrade-a000"]', '2024-07-01 01:00:00.000000'),
           ('00000000-0000-4000-8001-000000000002', 'team:up-names', 'unread default',
            '["@cc-upgrade-a000"]', '2024-07-01 01:01:00.000000'),
           ('00000000-0000-4000-8001-000000000003', 'team:up-names', 'unread declared',
            '["upgrade-review"]', '2024-07-01 01:02:00.000000'),
           ('00000000-0000-4000-8001-000000000004', 'team:up-task', 'already read task',
            '["task-1234abcd"]', '2024-07-01 01:03:00.000000'),
           ('00000000-0000-4000-8001-000000000005', 'team:up-task', 'unread legacy task',
            '["task-1234abcd"]', '2024-07-01 01:04:00.000000'),
           ('00000000-0000-4000-8001-000000000006', 'team:up-shared', 'already read shared',
            '["leader-cc"]', '2024-07-01 01:05:00.000000'),
           ('00000000-0000-4000-8001-000000000007', 'team:up-shared', 'unread legacy shared CC',
            '["@leader-cc"]', '2024-07-01 01:06:00.000000'),
           ('00000000-0000-4000-8001-000000000008', 'team:up-names', 'unread Codex session',
            '["codex-upgrade-b000"]', '2024-07-01 01:07:00.000000'),
           ('00000000-0000-4000-8001-000000000009', 'team:up-shared', 'unread legacy shared Codex',
            '["leader-codex"]', '2024-07-01 01:08:00.000000'),
           ('00000000-0000-4000-8001-000000000010', 'team:up-names', 'never held name',
            '["never-held"]', '2024-07-01 01:09:00.000000')
)
INSERT INTO channel_messages (id, channel, sender, content, mentions, metadata, project_id, created_at)
SELECT messages.id, channel, 'fixture-sender', content, mentions, '{"fixture":"upgrade","序号":1}', projects.id, sent_at
FROM messages CROSS JOIN projects;

WITH cursors(reader, channel, last_read_at) AS (
    VALUES ('cc-upgrade-a000', 'team:up-names', '2024-07-01 01:00:00.000000'),
           ('task-1234abcd', 'team:up-task', '2024-07-01 01:03:00.000000'),
           ('leader-cc', 'team:up-shared', '2024-07-01 01:05:00.000000')
)
INSERT INTO channel_read_cursors (reader, channel, project_id, last_read_at, origin_node)
SELECT reader, channel, projects.id, last_read_at, 'fixture-node'
FROM cursors CROSS JOIN projects;

-- 旧版检测器的逐名字键。两个历史通知还开着，另一个是已清的历史。
WITH findings(catalog_id, reader, channel, stamp, status, cleared_at) AS (
    VALUES ('channel_mention', 'task-1234abcd', 'team:up-task', '2024-07-01 01:04:00', 'active', NULL),
           ('channel_shared_mention', 'leader-cc', 'team:up-shared', '2024-07-01 01:06:00', 'active', NULL),
           ('channel_mention', 'cc-upgrade-a000', 'team:up-names', '2024-07-01 01:00:00', 'cleared',
            '2024-07-01 01:00:00.000000')
)
INSERT INTO notices (key, catalog_id, variant, params, project_id, session_id, host,
                     source, status, first_seen_at, last_seen_at, cleared_at)
SELECT catalog_id || ':' || reader || ':' || projects.id || ':upgrade-cc-a:' ||
       replace(stamp, ' ', 'T') || '+00:00', catalog_id, '',
       json_object('n', 1, 'reader', reader, 'channel', channel, 'sender', 'fixture-sender'),
       projects.id, 'upgrade-cc-a', 'cc', 'channels', status,
       stamp || '.000000', stamp || '.000000', cleared_at
FROM findings CROSS JOIN projects;
