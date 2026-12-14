const assert = require('node:assert/strict');
const test = require('node:test');
const { createSnapshot } = require('./extension');

const threadId = '3af6be74-166f-4a4e-b7a2-4ae32a63606f';
const workspaceRoot = '/tmp/example-project';

class CustomInput {
    constructor(path, { query = '', viewType = 'chatgpt.conversationEditor' } = {}) {
        this.uri = { scheme: 'openai-codex', authority: 'route', path, query, fragment: '' };
        this.viewType = viewType;
    }
}

class WebviewInput {
    constructor(viewType) {
        this.viewType = viewType;
    }
}

function tab(input, isActive = false) {
    return {
        input,
        isActive,
        get label() {
            throw new Error('The Codex label may contain message text');
        },
    };
}

function workbench(tabs) {
    const group = { isActive: true, tabs };
    const vscode = {
        TabInputCustom: CustomInput,
        TabInputWebview: WebviewInput,
        window: { tabGroups: { all: [group] } },
        workspace: { workspaceFolders: [{ uri: { scheme: 'file', fsPath: workspaceRoot } }] },
        env: {},
    };
    return { vscode, group, snapshot: createSnapshot(vscode) };
}

test('opening, selecting, moving and closing tabs updates the on-demand snapshot', () => {
    // Given a Codex thread alongside a draft and a non-Codex editor.
    const thread = tab(new CustomInput(`/local/${threadId}`), true);
    const draft = tab(new CustomInput('/extension/panel/new'));
    const other = tab(new CustomInput(`/local/${threadId}`, { viewType: 'other.extension' }));
    const { group, snapshot } = workbench([thread, draft, other]);

    // When the user queries, then switches to the draft and reorders the tabs.
    assert.deepEqual(snapshot(), {
        workspaceRoot,
        tabs: [
            { slot: 1, source: 'thread-uri', threadId, active: true },
            { slot: 2, source: 'unbound-editor', threadId: null, active: false },
        ],
    });
    thread.isActive = false;
    draft.isActive = true;
    group.tabs = [draft, other, thread];

    // Then slot IDs stay stable and the closed tab disappears on the next query.
    assert.deepEqual(snapshot().tabs.map(({ slot, active }) => [slot, active]), [[2, true], [1, false]]);
    group.tabs = [other, thread];
    assert.deepEqual(snapshot().tabs.map(({ slot }) => slot), [1]);
});

test('unresolved Codex tabs offer no thread UUID', () => {
    // Given routes with an unsupported host, a nonconforming UUID and a generic panel.
    const { snapshot } = workbench([
        tab(new CustomInput(`/local/${threadId}`, { query: 'hostId=remote' })),
        tab(new CustomInput('/local/missing')),
        tab(new WebviewInput('chatgpt.panelView')),
    ]);

    // When queried, then each remains unknown and no thread is inferred from its label.
    assert.deepEqual(snapshot().tabs.map(({ source, threadId }) => [source, threadId]), [
        ['unbound-editor', null], ['unbound-editor', null], ['unclassified-panel', null],
    ]);
});

test('unknown tabs have no inferred workspace in empty, remote or multi-root windows', () => {
    // Given one local unbound tab, then its window changes workspace scope.
    const { vscode, snapshot } = workbench([tab(new CustomInput('/extension/panel/new'))]);
    const folders = vscode.workspace.workspaceFolders;
    vscode.workspace.workspaceFolders = [...folders, { uri: { scheme: 'file', fsPath: '/tmp/other' } }];
    assert.equal(snapshot().workspaceRoot, null);
    vscode.workspace.workspaceFolders = undefined;
    assert.equal(snapshot().workspaceRoot, null);
    vscode.workspace.workspaceFolders = folders;
    vscode.env.remoteName = 'ssh-remote';
    assert.equal(snapshot().workspaceRoot, null);
    assert.deepEqual(snapshot().tabs, []);
});
