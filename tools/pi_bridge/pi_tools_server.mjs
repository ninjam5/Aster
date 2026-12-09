// Aster <-> pi file-tool sidecar.
//
// Loads ONLY the tool implementations from the installed pi coding agent
// (@earendil-works/pi-coding-agent: read / edit / write / grep / find / ls) —
// no pi agent loop, no pi LLM calls, no sessions. Aster's own model decides
// which tool to call; this process just executes it.
//
// Protocol: one JSON object per line on stdin
//     {"id": "...", "tool": "read", "args": {...}}
// one JSON object per line on stdout
//     {"id": "...", "ok": true|false, "text": "...", "image": {"data", "mimeType"} | null}
// The first stdout line is {"ready": true, "tools": [...], "version": "..."}.
// Anything diagnostic goes to stderr — stdout carries protocol lines only.
//
// Usage: node pi_tools_server.mjs <pi-package-dir> <cwd> <tool,tool,...>

import { pathToFileURL } from "node:url";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createInterface } from "node:readline";

const [, , pkgDir, cwd, toolList] = process.argv;
if (!pkgDir || !cwd) {
    process.stderr.write("usage: node pi_tools_server.mjs <pi-package-dir> <cwd> [tools]\n");
    process.exit(2);
}

// Keep stdout clean even if a library logs.
const _write = process.stdout.write.bind(process.stdout);
console.log = (...a) => process.stderr.write(a.join(" ") + "\n");
console.info = console.log;
const send = (obj) => _write(JSON.stringify(obj) + "\n");

let version = "?";
try {
    version = JSON.parse(readFileSync(join(pkgDir, "package.json"), "utf-8")).version;
} catch { /* version is informational only */ }

const mod = await import(pathToFileURL(join(pkgDir, "dist", "core", "tools", "index.js")).href);
const wanted = (toolList || "read,edit,write,grep,find,ls").split(",").map((s) => s.trim()).filter(Boolean);
const all = mod.createAllTools(cwd);
const tools = {};
for (const name of wanted) {
    if (!all[name]) {
        process.stderr.write(`[pi-bridge] unknown tool skipped: ${name}\n`);
        continue;
    }
    tools[name] = all[name];
}

send({ ready: true, tools: Object.keys(tools), version });

function flatten(result) {
    const blocks = Array.isArray(result?.content) ? result.content : [];
    const text = blocks.filter((b) => b.type === "text").map((b) => b.text).join("\n");
    const img = blocks.find((b) => b.type === "image");
    return { text, image: img ? { data: img.data, mimeType: img.mimeType } : null };
}

// Calls run one at a time — pi's write/edit already serialise per file, and
// Aster issues file tools sequentially anyway.
let chain = Promise.resolve();
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
    if (!line.trim()) return;
    chain = chain.then(async () => {
        let req;
        try {
            req = JSON.parse(line);
        } catch (e) {
            send({ id: null, ok: false, text: `bad request: ${e.message}` });
            return;
        }
        const tool = tools[req.tool];
        if (!tool) {
            send({ id: req.id, ok: false, text: `unknown tool: ${req.tool}` });
            return;
        }
        try {
            const result = await tool.execute(String(req.id ?? "call"), req.args || {}, undefined, undefined, { cwd });
            const flat = flatten(result);
            send({ id: req.id, ok: !result?.isError, text: flat.text, image: flat.image });
        } catch (e) {
            send({ id: req.id, ok: false, text: String(e?.message || e) });
        }
    });
});
// stdin closed (Aster exited or restarted us): finish queued calls, then leave.
rl.on("close", () => { chain.finally(() => process.exit(0)); });
