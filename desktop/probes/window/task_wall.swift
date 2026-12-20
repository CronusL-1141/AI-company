import AppKit
import WebKit

private func taskWallURL(_ arguments: [String]) -> URL? {
    guard arguments.count == 2,
          let parts = URLComponents(string: arguments[1]),
          let port = parts.port, (1...65535).contains(port), port != 8000,
          arguments[1] == "http://127.0.0.1:\(port)/tasks" else { return nil }
    return parts.url
}

private func stop(_ message: String, status: Int32 = 1) -> Never {
    FileHandle.standardError.write(Data("\(message)\n".utf8))
    exit(status)
}

@MainActor
private final class TaskWallProbe: NSObject, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    private enum Milestone: String, CaseIterable {
        case ready = "READY"
        case created = "CREATED"
        case renamed = "RENAMED"
        case completed = "COMPLETED"
    }

    private let page: URL
    private var remaining = Milestone.allCases[...]
    private var startedNavigation = false
    private var webView: WKWebView?
    private var urlObservation: NSKeyValueObservation?

    init(page: URL) { self.page = page }

    func start(in directory: URL) {
        let deadline = DispatchTime.now() + .seconds(90)
        DispatchQueue.main.asyncAfter(deadline: deadline) {
            let next = self.remaining.first?.rawValue ?? "exit"
            stop("Timed out waiting for \(next).")
        }

        let host = page.absoluteString.dropFirst("http://".count).dropLast("tasks".count)
        let pattern = NSRegularExpression.escapedPattern(for: String(host))
        let escapedPattern = pattern.replacingOccurrences(of: "\\", with: "\\\\")
        let rules = """
        [
          {"trigger":{"url-filter":".*"},"action":{"type":"block"}},
          {"trigger":{"url-filter":"^http://\(escapedPattern)"},"action":{"type":"ignore-previous-rules"}},
          {"trigger":{"url-filter":"^ws://\(escapedPattern)"},"action":{"type":"ignore-previous-rules"}}
        ]
        """
        guard let ruleStore = WKContentRuleListStore(url: directory) else {
            stop("Could not open the temporary WebKit rule store.")
        }
        ruleStore.compileContentRuleList(forIdentifier: "probe-origin", encodedContentRuleList: rules) { list, _ in
            DispatchQueue.main.async {
                guard let list else { stop("Could not compile the WebKit origin rules.") }
                self.load(with: list)
            }
        }
    }

    private func load(with rules: WKContentRuleList) {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        if #available(macOS 14.0, *) {
            // This probe never joins a window. Keep the Dashboard's normal invalidation timers active.
            config.preferences.inactiveSchedulingPolicy = .none
        }
        config.preferences.javaScriptCanOpenWindowsAutomatically = false
        config.mediaTypesRequiringUserActionForPlayback = .all
        let controller = config.userContentController
        controller.add(rules)
        controller.add(self, contentWorld: .defaultClient, name: "taskWall")
        for script in [Self.reportVisible, Self.markSubscription] {
            controller.addUserScript(WKUserScript(
                source: script, injectionTime: .atDocumentStart, forMainFrameOnly: true, in: .page
            ))
        }
        controller.addUserScript(WKUserScript(
            source: Self.observeTaskWall, injectionTime: .atDocumentStart,
            forMainFrameOnly: true, in: .defaultClient
        ))

        let view = WKWebView(frame: NSRect(x: 0, y: 0, width: 1280, height: 800), configuration: config)
        webView = view
        view.navigationDelegate = self
        view.uiDelegate = self
        view.allowsLinkPreview = false
        view.allowsMagnification = false
        view.allowsBackForwardNavigationGestures = false
        if #available(macOS 12.0, *) { view.setAllMediaPlaybackSuspended(true) }
        urlObservation = view.observe(\.url, options: .new) { view, _ in
            if let url = view.url, url != self.page { stop("Task wall navigation rejected.") }
        }
        view.load(URLRequest(url: page, cachePolicy: .reloadIgnoringLocalCacheData))
    }

    // Outside a window WebKit reports the page hidden, and the Dashboard holds pushed refreshes for a
    // hidden page until it is shown. Observe it as the open desktop window the user looks at.
    private static let reportVisible = #"""
        Object.defineProperty(document, 'visibilityState', {get: () => 'visible'});
        Object.defineProperty(document, 'hidden', {get: () => false});
        """#

    // The Dashboard shows no connection state. The page's own event stream marks the document
    // while the service acknowledges its subscription to every event.
    private static let markSubscription = #"""
        window.WebSocket = class extends window.WebSocket {
            constructor(...args) {
                super(...args);
                const mark = subscribed => document.documentElement.toggleAttribute('data-probe-subscribed', subscribed);
                this.addEventListener('message', event => {
                    try {
                        const reply = JSON.parse(event.data);
                        if (reply.action === 'subscribe' && reply.detail === '*') mark(true);
                    } catch {}
                });
                this.addEventListener('close', () => mark(false));
            }
        };
        """#

    private static let observeTaskWall = #"""
        let lastSnapshot = '';
        const text = node => node.textContent.trim();
        const matches = (selector, test) => Array.from(document.querySelectorAll(selector))
            .some(node => test(text(node)));
        const card = title => Array.from(document.querySelectorAll('main [role="button"][aria-label]'))
            .some(node => node.getAttribute('aria-label') === title);

        function inspect() {
            const project = matches('main [data-slot="select-value"]', value => value === 'Desktop shared project');
            const subscribed = document.documentElement.hasAttribute('data-probe-subscribed');
            const created = card('cross-view-created');
            const renamed = card('cross-view-renamed');
            const completed = matches('main button[aria-expanded]', value => /^(?:Completed|已完成) 1(?:$| · )/.test(value));
            const snapshot = {project, subscribed, created, renamed, completed};
            const serialized = JSON.stringify(snapshot);
            if (serialized !== lastSnapshot) {
                lastSnapshot = serialized;
                window.webkit.messageHandlers.taskWall.postMessage(snapshot);
            }
        }

        new MutationObserver(inspect).observe(document, {
            childList: true, subtree: true, characterData: true,
            attributes: true, attributeFilter: ['data-probe-subscribed', 'aria-label'],
        });
        inspect();
        """#

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame, webView?.url == page,
              let state = message.body as? [String: Bool], state["project"] == true,
              let next = remaining.first else { return }
        let reached: Bool
        switch next {
        case .ready: reached = state["subscribed"] == true
        case .created: reached = state["created"] == true
        case .renamed: reached = state["created"] == false && state["renamed"] == true
        case .completed:
            reached = state["created"] == false && state["renamed"] == false && state["completed"] == true
        }
        guard reached else {
            let flags = ["subscribed", "created", "renamed", "completed"].map { state[$0] == true ? "1" : "0" }
            FileHandle.standardError.write(Data("Awaiting \(next.rawValue), DOM flags \(flags.joined())\n".utf8))
            return
        }
        remaining.removeFirst()
        FileHandle.standardOutput.write(Data("\(next.rawValue)\n".utf8))
        if remaining.isEmpty { exit(0) }
    }

    func webView(_ view: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard action.targetFrame?.isMainFrame == true else {
            decisionHandler(.cancel)
            return
        }
        guard !startedNavigation, action.request.url == page, action.request.httpMethod == "GET" else {
            decisionHandler(.cancel)
            stop("Task wall navigation rejected.")
        }
        startedNavigation = true
        decisionHandler(.allow)
    }

    func webView(_ view: WKWebView, didReceiveServerRedirectForProvisionalNavigation navigation: WKNavigation!) {
        stop("Task wall navigation redirect rejected.")
    }

    func webView(_ view: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        guard response.isForMainFrame, response.response.url == page,
              (response.response as? HTTPURLResponse)?.statusCode == 200,
              response.response.mimeType == "text/html" else {
            decisionHandler(.cancel)
            stop("Unexpected task wall navigation response.")
        }
        decisionHandler(.allow)
    }

    func webView(_ view: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        stop("Task wall navigation failed.")
    }

    func webView(_ view: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        stop("Task wall navigation failed after loading began.")
    }

    func webViewWebContentProcessDidTerminate(_ view: WKWebView) {
        stop("WebKit content process terminated.")
    }

    func webView(_ view: WKWebView, didReceive challenge: URLAuthenticationChallenge,
                 completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        completionHandler(.cancelAuthenticationChallenge, nil)
    }

    func webView(_ view: WKWebView, createWebViewWith config: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? { nil }

    func webView(_ view: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        completionHandler()
    }

    func webView(_ view: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        completionHandler(false)
    }

    func webView(_ view: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String,
                 defaultText: String?, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (String?) -> Void) {
        completionHandler(nil)
    }

    func webView(_ view: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        completionHandler(nil)
    }

    @available(macOS 12.0, *)
    func webView(_ view: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        decisionHandler(.deny)
    }
}

guard let page = taskWallURL(CommandLine.arguments) else {
    stop("Expected one URL for the isolated loopback task wall.", status: 2)
}
guard let tmp = ProcessInfo.processInfo.environment["TMPDIR"], tmp.hasPrefix("/") else {
    stop("Set TMPDIR to an isolated directory before starting the probe.", status: 2)
}
guard #available(macOS 11.0, *) else { stop("This probe requires macOS 11 or later.") }

MainActor.assumeIsolated {
    let app = NSApplication.shared
    if app.activationPolicy() != .prohibited { _ = app.setActivationPolicy(.prohibited) }
    guard app.activationPolicy() == .prohibited else {
        stop("Could not prohibit native windows and activation.")
    }
    let probe = TaskWallProbe(page: page)
    probe.start(in: URL(fileURLWithPath: tmp, isDirectory: true))
}
RunLoop.main.run()
stop("WebKit run loop stopped.")
