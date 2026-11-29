/**
 * Review-oriented session panel.
 *
 * The webview renders ordered evidence for active and historical sessions.
 * All actions stay local: comparison runs the CLI, minimized share writes a
 * content-free HTML file, and OTLP export writes JSON without an endpoint.
 */

import { execFile } from "child_process";
import * as fs from "fs";
import * as path from "path";
import * as vscode from "vscode";
import {
  buildReviewModel,
  CliHealth,
  DEFAULT_TRACE_DIR,
  loadAnnotations,
  loadStoredReview,
  renderMinimizedReviewHtml,
  ReviewModel,
} from "./reviewModel";
import { SessionState } from "./traceStore";

interface CliResult {
  stdout: string;
  stderr: string;
  failed: boolean;
}

function runCli(args: string[]): Promise<CliResult> {
  return new Promise((resolve, reject) => {
    execFile(
      "agent-strace",
      args,
      { encoding: "utf8", maxBuffer: 8 * 1024 * 1024 },
      (error, stdout, stderr) => {
        if (error && !stdout && "code" in error && error.code === "ENOENT") {
          reject(new Error("agent-strace CLI was not found on PATH."));
          return;
        }
        resolve({
          stdout: String(stdout ?? ""),
          stderr: String(stderr ?? ""),
          failed: Boolean(error),
        });
      },
    );
  });
}

export class EventStreamPanel implements vscode.WebviewViewProvider {
  public static readonly viewId = "agentTrace.eventStream";

  private view?: vscode.WebviewView;
  private currentState: SessionState | null = null;
  private selectedSessionId: string | null = null;
  private currentModel: ReviewModel | null = null;
  // Bumped on every webview reset, so an async result started for an earlier
  // view is dropped even if the same session is selected again.
  private viewGeneration = 0;
  // Bumped on every showSession() call; only the latest call may post.
  private showRequest = 0;
  private readonly exactHealth = new Map<string, CliHealth>();
  // Per session: the number of the last health lookup started, and of the
  // last one whose result was taken. A lookup that finishes after a newer
  // one was taken is dropped.
  private readonly healthStarted = new Map<string, number>();
  private readonly healthTaken = new Map<string, number>();
  // Live refreshes run one at a time per session; a refresh asked for while
  // one runs is run once more when it finishes.
  private readonly healthRefreshing = new Set<string>();
  private readonly healthRefreshDirty = new Set<string>();
  private readonly healthRefreshTimers = new Map<
    string,
    ReturnType<typeof setTimeout>
  >();

  constructor(
    private readonly extensionUri: vscode.Uri,
    private readonly traceDir: string,
    // The agentTrace.traceDir setting as configured, for the review hint.
    private readonly traceDirSetting: string = DEFAULT_TRACE_DIR,
  ) {}

  resolveWebviewView(
    webviewView: vscode.WebviewView,
    _context: vscode.WebviewViewResolveContext,
    _token: vscode.CancellationToken,
  ): void {
    this.view = webviewView;
    webviewView.webview.options = { enableScripts: true };
    webviewView.webview.html = this._buildHtml(webviewView.webview);
    webviewView.webview.onDidReceiveMessage((message: unknown) => {
      void this._handleMessage(message);
    });

    if (
      this.selectedSessionId &&
      this.selectedSessionId !== this.currentState?.sessionId
    ) {
      void this.showSession(this.selectedSessionId);
    } else if (this.currentState) {
      this._postLiveReview(this.currentState);
    } else if (this.selectedSessionId) {
      void this.showSession(this.selectedSessionId);
    }
  }

  onSessionStart(state: SessionState): void {
    this.currentState = state;
    this.selectedSessionId = state.sessionId;
    this._resetView();
    this._postLiveReview(state);
    void this._refreshHealth(state.sessionId);
  }

  onSessionEnd(state: SessionState): void {
    this.currentState = null;
    if (this.selectedSessionId !== state.sessionId) {
      return;
    }
    this.selectedSessionId = state.sessionId;
    this._postLiveReview(state);
    this.view?.webview.postMessage({ type: "sessionEnd" });
    void this.showSession(state.sessionId);
  }

  onStateChange(state: SessionState): void {
    this.currentState = state;
    if (this.selectedSessionId === state.sessionId) {
      this._postLiveReview(state);
      this._scheduleHealthRefresh(state.sessionId);
    }
  }

  async showSession(sessionId: string): Promise<void> {
    const request = ++this.showRequest;
    const switched = this.selectedSessionId !== sessionId;
    if (switched) {
      this._resetView();
    }
    this.selectedSessionId = sessionId;
    // The live session keeps its pause and resume controls when it is picked
    // from the session browser; the stored review would drop them.
    if (this.currentState?.sessionId === sessionId) {
      this._postLiveReview(this.currentState);
      await this._refreshHealth(sessionId);
      return;
    }
    let structural: ReviewModel;
    try {
      structural = loadStoredReview(
        this.traceDir,
        sessionId,
        this.exactHealth.get(sessionId),
        this.traceDirSetting,
      );
    } catch (error) {
      // Nothing from an earlier review of this session may stay on screen
      // or be acted on.
      if (!switched) {
        this._resetView();
      }
      this.view?.webview.postMessage({
        type: "error",
        message: error instanceof Error ? error.message : String(error),
      });
      return;
    }
    try {
      this._postReview(structural, null);
      const lookup = this._startHealthLookup(sessionId);
      const health = await this._loadHealth(sessionId).catch((error: unknown) => {
        this._takeHealthLookup(sessionId, lookup);
        throw error;
      });
      if (request !== this.showRequest || this.selectedSessionId !== sessionId) {
        return;
      }
      if (this._takeHealthLookup(sessionId, lookup)) {
        this.exactHealth.set(sessionId, health);
      }
      if (this.currentState?.sessionId === sessionId) {
        this._postLiveReview(this.currentState);
        return;
      }
      this._postReview(
        loadStoredReview(
          this.traceDir,
          sessionId,
          this.exactHealth.get(sessionId),
          this.traceDirSetting,
        ),
        null,
      );
    } catch (error) {
      // A newer showSession() call or another session took the view, or this
      // one went live (the live path hides health failures), while the
      // health lookup was pending.
      if (
        request !== this.showRequest ||
        this.selectedSessionId !== sessionId ||
        this.currentState?.sessionId === sessionId
      ) {
        return;
      }
      this.view?.webview.postMessage({
        type: "error",
        message: error instanceof Error ? error.message : String(error),
      });
    }
  }

  private _resetView(): void {
    this.viewGeneration++;
    this.currentModel = null;
    this.view?.webview.postMessage({ type: "reset" });
  }

  // The review the actions act on: only one that belongs to the selected
  // session. After a load error there is none, and the action says so.
  private _shownModel(): ReviewModel | null {
    const model = this.currentModel;
    if (model && model.session.session_id === this.selectedSessionId) {
      return model;
    }
    vscode.window.showWarningMessage(
      "agent-trace: No session review is loaded. Select a session that loads without errors.",
    );
    return null;
  }

  private _startHealthLookup(sessionId: string): number {
    const lookup = (this.healthStarted.get(sessionId) ?? 0) + 1;
    this.healthStarted.set(sessionId, lookup);
    return lookup;
  }

  // True when this lookup is newer than any result already taken; marks it
  // taken so an older one that finishes later is dropped.
  private _takeHealthLookup(sessionId: string, lookup: number): boolean {
    if (lookup <= (this.healthTaken.get(sessionId) ?? 0)) {
      return false;
    }
    this.healthTaken.set(sessionId, lookup);
    return true;
  }

  private _isCurrentView(generation: number, sessionId: string): boolean {
    return generation === this.viewGeneration && this.selectedSessionId === sessionId;
  }

  private _postLiveReview(state: SessionState): void {
    try {
      const model = buildReviewModel(
        state.meta,
        state.events,
        loadAnnotations(this.traceDir, state.sessionId),
        this.exactHealth.get(state.sessionId),
        { sessionId: state.sessionId, traceDirSetting: this.traceDirSetting },
      );
      this._postReview(model, state);
    } catch (error) {
      this.view?.webview.postMessage({
        type: "error",
        message: error instanceof Error ? error.message : String(error),
      });
    }
  }

  private _postReview(model: ReviewModel, liveState: SessionState | null): void {
    this.currentModel = model;
    this.view?.webview.postMessage({
      type: "review",
      model,
      controls: {
        live: Boolean(liveState),
        paused: liveState?.paused ?? false,
        activeTool: liveState?.activeTool ?? null,
        cost: liveState?.estimatedCostUsd.toFixed(4) ?? null,
      },
    });
  }

  private async _refreshHealth(sessionId: string): Promise<void> {
    if (this.healthRefreshing.has(sessionId)) {
      this.healthRefreshDirty.add(sessionId);
      return;
    }
    this.healthRefreshing.add(sessionId);
    try {
      const lookup = this._startHealthLookup(sessionId);
      let health: CliHealth;
      try {
        health = await this._loadHealth(sessionId);
      } catch {
        // Structural review remains available when the CLI is not on PATH.
        this._takeHealthLookup(sessionId, lookup);
        return;
      }
      if (!this._takeHealthLookup(sessionId, lookup)) {
        return;
      }
      this.exactHealth.set(sessionId, health);
      if (
        this.selectedSessionId !== sessionId ||
        this.currentState?.sessionId !== sessionId
      ) {
        return;
      }
      this._postLiveReview(this.currentState);
    } finally {
      this.healthRefreshing.delete(sessionId);
      if (
        this.healthRefreshDirty.delete(sessionId) &&
        this.selectedSessionId === sessionId &&
        this.currentState?.sessionId === sessionId
      ) {
        void this._refreshHealth(sessionId);
      }
    }
  }

  private _scheduleHealthRefresh(sessionId: string): void {
    const existing = this.healthRefreshTimers.get(sessionId);
    if (existing) {
      clearTimeout(existing);
    }
    const timer = setTimeout(() => {
      this.healthRefreshTimers.delete(sessionId);
      void this._refreshHealth(sessionId);
    }, 400);
    this.healthRefreshTimers.set(sessionId, timer);
  }

  private async _loadHealth(sessionId: string): Promise<CliHealth> {
    const result = await runCli([
      "--trace-dir",
      this.traceDir,
      "health",
      sessionId,
      "--format",
      "json",
    ]);
    try {
      return JSON.parse(result.stdout) as CliHealth;
    } catch {
      throw new Error(result.stderr.trim() || "Evidence health JSON was unavailable.");
    }
  }

  private async _handleMessage(raw: unknown): Promise<void> {
    if (typeof raw !== "object" || raw === null) {
      return;
    }
    const message = raw as { command?: string };
    if (message.command === "pause") {
      await vscode.commands.executeCommand("agentTrace.pauseAgent");
    } else if (message.command === "resume") {
      await vscode.commands.executeCommand("agentTrace.resumeAgent");
    } else if (message.command === "compare") {
      await this._compareCurrentSession();
    } else if (message.command === "saveMinimizedShare") {
      await this._saveMinimizedShare();
    } else if (message.command === "exportOtlp") {
      await this._exportOtlp();
    } else if (message.command === "verifyLiveCapture") {
      await this._verifyLiveCapture();
    }
  }

  private async _compareCurrentSession(): Promise<void> {
    const current = this._shownModel()?.session.session_id;
    if (!current) {
      return;
    }
    const generation = this.viewGeneration;
    const sessions = this._sessionChoices().filter((choice) => choice.id !== current);
    const selected = await vscode.window.showQuickPick(sessions, {
      placeHolder: "Choose a local session to compare",
      matchOnDescription: true,
    });
    if (!selected || !this._isCurrentView(generation, current)) {
      return;
    }
    try {
      const result = await runCli([
        "--trace-dir",
        this.traceDir,
        "compare",
        current,
        selected.id,
        "--format",
        "json",
      ]);
      if (result.failed) {
        throw new Error(result.stderr.trim() || "Session comparison failed.");
      }
      const report: unknown = JSON.parse(result.stdout);
      if (!this._isCurrentView(generation, current)) {
        return;
      }
      this.view?.webview.postMessage({ type: "comparison", report });
    } catch (error) {
      if (!this._isCurrentView(generation, current)) {
        return;
      }
      vscode.window.showErrorMessage(
        `agent-trace: ${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  private _sessionChoices(): Array<vscode.QuickPickItem & { id: string }> {
    try {
      return fs.readdirSync(this.traceDir).flatMap((id) => {
        const metaPath = path.join(this.traceDir, id, "meta.json");
        try {
          const meta = JSON.parse(fs.readFileSync(metaPath, "utf8")) as {
            agent_name?: string;
            started_at?: number;
          };
          return [{
            id,
            label: id.slice(0, 12),
            description: [
              meta.agent_name,
              meta.started_at ? new Date(meta.started_at * 1000).toLocaleString() : "",
            ].filter(Boolean).join(" | "),
          }];
        } catch {
          return [];
        }
      });
    } catch {
      return [];
    }
  }

  private async _saveMinimizedShare(): Promise<void> {
    // The view can switch sessions while the dialog is open; save the review
    // that was shown when the user asked.
    const model = this._shownModel();
    if (!model) {
      return;
    }
    const target = await vscode.window.showSaveDialog({
      defaultUri: vscode.Uri.file(path.join(
        path.dirname(this.traceDir),
        `review-${model.session.session_id.slice(0, 12)}-minimized.html`,
      )),
      filters: { "HTML files": ["html"] },
      saveLabel: "Save minimized review",
    });
    if (!target) {
      return;
    }
    await vscode.workspace.fs.writeFile(
      target,
      Buffer.from(renderMinimizedReviewHtml(model), "utf8"),
    );
    vscode.window.showInformationMessage("Privacy-minimized review saved locally.");
  }

  private async _exportOtlp(): Promise<void> {
    const sessionId = this._shownModel()?.session.session_id;
    if (!sessionId) {
      return;
    }
    const target = await vscode.window.showSaveDialog({
      defaultUri: vscode.Uri.file(path.join(
        path.dirname(this.traceDir),
        `trace-${sessionId.slice(0, 12)}-otlp.json`,
      )),
      filters: { "JSON files": ["json"] },
      saveLabel: "Export OTLP JSON",
    });
    if (!target) {
      return;
    }
    try {
      const result = await runCli([
        "--trace-dir",
        this.traceDir,
        "export",
        sessionId,
        "--format",
        "otlp",
        "--output",
        target.fsPath,
      ]);
      if (result.failed) {
        throw new Error(result.stderr.trim() || "OTLP export failed.");
      }
      vscode.window.showInformationMessage("OTLP JSON saved locally.");
    } catch (error) {
      vscode.window.showErrorMessage(
        `agent-trace: ${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  private async _verifyLiveCapture(): Promise<void> {
    const model = this._shownModel();
    if (!model) {
      return;
    }
    const provider = model.session.provider;
    if (provider !== "claude" && provider !== "codex") {
      vscode.window.showWarningMessage(
        "Live capture verification currently supports Claude Code and Codex.",
      );
      return;
    }
    const sessionId = model.session.session_id;
    const generation = this.viewGeneration;
    try {
      const result = await runCli([
        "--trace-dir",
        this.traceDir,
        "setup",
        "--cli",
        provider,
        "--verify",
        "--live",
        "--session",
        sessionId,
      ]);
      if (!this._isCurrentView(generation, sessionId)) {
        return;
      }
      this.view?.webview.postMessage({
        type: "liveCapture",
        result: {
          ok: !result.failed,
          output: [result.stdout.trim(), result.stderr.trim()]
            .filter(Boolean)
            .join("\n"),
        },
      });
    } catch (error) {
      if (!this._isCurrentView(generation, sessionId)) {
        return;
      }
      this.view?.webview.postMessage({
        type: "liveCapture",
        result: {
          ok: false,
          output: error instanceof Error ? error.message : String(error),
        },
      });
    }
  }

  private _getNonce(): string {
    let text = "";
    const possible = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
    for (let index = 0; index < 32; index++) {
      text += possible.charAt(Math.floor(Math.random() * possible.length));
    }
    return text;
  }

  private _buildHtml(_webview: vscode.Webview): string {
    const htmlPath = path.join(this.extensionUri.fsPath, "media", "panel.html");
    const nonce = this._getNonce();
    return fs.readFileSync(htmlPath, "utf8").replace(/NONCE_PLACEHOLDER/g, nonce);
  }
}
