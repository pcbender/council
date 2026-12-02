"""JavaScript shipped as Python data for compatibility with older Council updaters."""

EXTENSION_SOURCE = r"""
import { spawn } from "node:child_process";
import { isAbsolute, join } from "node:path";

const text = { type: "string" };
const count = { type: "integer", minimum: 0 };
const args = { type: "array", items: text, minItems: 1 };
const tools = {
    council: {
        description: "Run a Council CLI operation. Transfers and installation commands belong in your own terminal.",
        properties: { args }, required: ["args"],
    },
    git: {
        description: "Inspect Git state using an argv array. Put literal paths after --. Use -C for a registered Council worktree.",
        properties: { args }, required: ["args"],
    },
    git_commit: {
        description: "Commit staged changes in a registered Council worktree on a council/* branch.",
        properties: { worktree: text, message: text }, required: ["worktree", "message"],
    },
    git_merge: {
        description: "Ask the user to merge a local council/* branch into the checkout's current integration branch.",
        properties: { branch: text }, required: ["branch"],
    },
    read_file: {
        description: "Read up to 256 KB or 2000 lines from a UTF-8 checkout file. Offset is a zero-based line number.",
        properties: { path: text, offset: count, limit: count }, required: ["path"],
    },
    list_files: {
        description: "List up to 2000 immediate entry names in a checkout directory. Defaults to the checkout root.",
        properties: { path: text }, required: [],
    },
    write_file: {
        description: "Write a Markdown file under .council/runs.",
        properties: { path: text, content: text }, required: ["path", "content"],
    },
    run_tests: {
        description: "Ask the user to run the exact test command without a shell in a registered Council worktree.",
        properties: { worktree: text, command: text }, required: ["worktree", "command"],
    },
};

const outputLimit = 2 * 1024 * 1024;
const checkTimeout = 120_000;
const runTimeout = 3_660_000;

function helper(tool, mode, request, signal) {
    const python = process.env.COUNCIL_PYTHON;
    const script = process.env.COUNCIL_PI_TOOLS;
    const council = process.env.COUNCIL_SCRIPT;
    if (![python, script, council].every(value => value && isAbsolute(value))) {
        throw new Error("Missing trusted Council launcher paths.");
    }
    if (signal?.aborted) throw new Error("Council tool cancelled.");

    return new Promise((resolve, reject) => {
        const windows = process.platform === "win32";
        const child = spawn(python, ["-I", "-X", "utf8", script, mode, tool], {
            stdio: ["pipe", "pipe", "ignore"], windowsHide: true, shell: false, detached: !windows,
            env: { ...process.env, COUNCIL_PI_CANCEL_PIPE: "1" },
        });
        const chunks = [];
        let size = 0;
        let failed = false;
        let escalation;
        const timer = setTimeout(() => fail("Council helper timed out."),
                                 mode === "check" ? checkTimeout : runTimeout);
        const abort = () => fail("Council tool cancelled.");
        function signalGroup(signalName) {
            try { process.kill(-child.pid, signalName); } catch { /* The group may have exited. */ }
        }
        function forceTreeExit() {
            if (!windows) {
                signalGroup("SIGKILL");
                return;
            }
            const taskkill = join(process.env.SystemRoot || "C:\\Windows", "System32", "taskkill.exe");
            const killer = spawn(taskkill, ["/T", "/F", "/PID", String(child.pid)], {
                stdio: "ignore", windowsHide: true, shell: false,
            });
            killer.on("error", () => child.kill("SIGKILL"));
            killer.on("exit", code => { if (code !== 0) child.kill("SIGKILL"); });
        }
        function fail(message) {
            if (failed) return;
            failed = true;
            clearTimeout(timer);
            signal?.removeEventListener("abort", abort);
            child.stdin.destroy();
            if (child.pid) {
                if (!windows) signalGroup("SIGTERM");
                escalation = setTimeout(forceTreeExit, 1500);
            }
            reject(new Error(message));
        }
        signal?.addEventListener("abort", abort, { once: true });
        child.on("error", () => fail("Council helper failed to start."));
        child.on("exit", () => child.stdin.destroy());
        child.stdout.on("error", () => fail("Council helper output could not be read."));
        child.stdin.on("error", () => fail("Council helper did not accept its input."));
        child.stdout.on("data", chunk => {
            size += chunk.length;
            if (size > outputLimit) {
                fail("Council helper exceeded its output limit.");
            } else {
                chunks.push(chunk);
            }
        });
        child.on("close", code => {
            clearTimeout(timer);
            clearTimeout(escalation);
            signal?.removeEventListener("abort", abort);
            if (failed) return;
            if (code !== 0) {
                reject(new Error("Council helper exited unsuccessfully."));
                return;
            }
            try {
                resolve(JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks))));
            } catch {
                reject(new Error("Council helper returned invalid JSON."));
            }
        });
        if (signal?.aborted) abort();
        else child.stdin.write(request + "\n", "utf8");
    });
}

export default function (pi) {
    const names = new Set(Object.keys(tools));
    const cwd = process.cwd();
    pi.on("tool_call", event => {
        if (!names.has(event.toolName)) {
            return { block: true, reason: "Only typed Council tools are available in this session." };
        }
    });
    for (const [name, { description, properties, required }] of Object.entries(tools)) {
        pi.registerTool({
            name,
            label: name,
            description,
            promptGuidelines: [description],
            executionMode: "sequential",
            parameters: { type: "object", properties, required, additionalProperties: false },
            async execute(_id, params, signal, _update, ctx) {
                function response(message, isError = false) {
                    return { content: [{ type: "text", text: message }], details: {}, isError };
                }
                try {
                    const request = JSON.stringify({ cwd, params });
                    const check = await helper(name, "check", request, signal);
                    if (typeof check?.reason !== "string" || !["allow", "ask", "deny"].includes(check.decision)) {
                        return response("Council helper returned an invalid decision.", true);
                    }
                    if (check.decision === "deny") return response(check.reason, true);
                    let approved = false;
                    if (check.decision === "ask") {
                        approved = ctx.hasUI === true
                            && (await ctx.ui.confirm("Council chair approval", check.reason)) === true;
                        if (!approved) return response("Council tool requires user approval.", true);
                    }
                    const input = approved ? JSON.stringify({ ...JSON.parse(request), confirmed: check.reason }) : request;
                    const run = await helper(name, "run", input, signal);
                    if (typeof run?.ok !== "boolean" || typeof run.text !== "string") {
                        return response("Council helper returned an invalid result.", true);
                    }
                    return response(run.text, !run.ok);
                } catch (error) {
                    return response(error instanceof Error ? error.message : "Council tool failed.", true);
                }
            },
        });
    }
}
"""
