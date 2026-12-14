const { randomBytes } = require('node:crypto');
const fs = require('node:fs/promises');
const net = require('node:net');
const path = require('node:path');

const editorType = 'chatgpt.conversationEditor';
const panelType = 'chatgpt.panelView';
const threadRoute = /^\/local\/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})$/i;

function threadFromUri(uri) {
    if (uri.scheme !== 'openai-codex' || uri.authority !== 'route' || uri.fragment || uri.query) {
        return null;
    }
    return threadRoute.exec(uri.path)?.[1].toLowerCase() ?? null;
}

function describeTab(vscode, input) {
    if (input instanceof vscode.TabInputCustom && input.viewType === editorType) {
        const threadId = threadFromUri(input.uri);
        return { source: threadId ? 'thread-uri' : 'unbound-editor', threadId };
    }
    if (input instanceof vscode.TabInputWebview && input.viewType === panelType) {
        return { source: 'unclassified-panel', threadId: null };
    }
    return null;
}

function createSnapshot(vscode) {
    const slots = new WeakMap();
    let nextSlot = 1;
    return () => {
        if (vscode.env.remoteName) {
            return { workspaceRoot: null, tabs: [] };
        }
        const folders = vscode.workspace.workspaceFolders;
        const uri = folders?.length === 1 ? folders[0].uri : null;
        const workspaceRoot = uri?.scheme === 'file' && path.isAbsolute(uri.fsPath) ? uri.fsPath : null;
        const tabs = [];
        for (const group of vscode.window.tabGroups.all) {
            for (const tab of group.tabs) {
                const details = describeTab(vscode, tab.input);
                if (!details) {
                    continue;
                }
                if (!slots.has(tab)) {
                    slots.set(tab, nextSlot++);
                }
                tabs.push({ slot: slots.get(tab), ...details, active: group.isActive && tab.isActive });
            }
        }
        return { workspaceRoot, tabs };
    };
}

async function createEndpoint(vscode, directory, uid) {
    try {
        await fs.mkdir(directory, { mode: 0o700 });
    } catch (error) {
        if (error.code !== 'EEXIST') {
            throw error;
        }
    }
    const info = await fs.lstat(directory);
    if (!info.isDirectory() || info.uid !== uid || (info.mode & 0o777) !== 0o700) {
        throw new Error('The bridge directory must be private and owned by the current user');
    }
    const pid = process.pid;
    const session = randomBytes(8).toString('hex');
    const endpoint = path.join(directory, `${pid}-${session}.sock`);
    // Unix sockets are limited to 104 bytes on macOS, including the terminator.
    if (Buffer.byteLength(endpoint) >= 104) {
        throw new Error('The bridge socket path is too long');
    }
    const snapshot = createSnapshot(vscode);
    const server = net.createServer(connection => {
        connection.on('error', () => connection.destroy());
        connection.end(JSON.stringify({ protocol: 1, pid, session, ...snapshot() }));
    });
    await new Promise((resolve, reject) => {
        server.once('error', reject);
        server.listen(endpoint, () => {
            server.off('error', reject);
            resolve();
        });
    });
    server.on('error', error => console.warn('AI Team OS Codex Window Discovery:', error.message));
    try {
        await fs.chmod(endpoint, 0o600);
    } catch (error) {
        server.close();
        throw error;
    }
    return { dispose: () => server.close() };
}

async function activate(context) {
    const vscode = require('vscode');
    if (!['darwin', 'linux'].includes(process.platform) || vscode.env.remoteName) {
        return;
    }
    const uid = process.getuid();
    const directory = process.env.AITEAM_VSCODE_SOCKET_DIR ?? `/tmp/aiteam-vscode-${uid}`;
    if (!path.isAbsolute(directory)) {
        throw new Error('The bridge directory path must be absolute');
    }
    context.subscriptions.push(await createEndpoint(vscode, directory, uid));
}

module.exports = { activate, createSnapshot };
