import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

function mockOpenCode() {
  globalThis.fetch = async (input, options) => {
    const url = new URL(input.url ?? input);
    if (
      url.href !== "https://opencode.ai/inference/go/openai/v1/chat/completions"
    )
      throw new Error(`Unexpected request: ${url}`);
    const { model, tools, messages, reasoning_effort } = JSON.parse(
      options.body,
    );
    if (
      model !== process.env.MIRA_TEST_MODEL ||
      reasoning_effort !== process.env.MIRA_TEST_EFFORT ||
      tools?.map(({ function: fn }) => fn.name).join() !== "submit_result" ||
      !messages[0]?.content.includes("Mira test instructions")
    )
      throw new Error(`Unexpected OpenCode request for ${model}`);

    const chunk = {
      id: "chatcmpl-mira-test",
      object: "chat.completion.chunk",
      created: 0,
      model,
      choices: [
        {
          index: 0,
          delta: {
            role: "assistant",
            tool_calls: [
              {
                index: 0,
                id: "call_mira_test",
                type: "function",
                function: {
                  name: "submit_result",
                  arguments: '{"result":"ok"}',
                },
              },
            ],
          },
          finish_reason: "tool_calls",
        },
      ],
      usage: { prompt_tokens: 20, completion_tokens: 10, total_tokens: 30 },
    };
    return new Response(`data: ${JSON.stringify(chunk)}\n\ndata: [DONE]\n\n`, {
      headers: { "Content-Type": "text/event-stream" },
    });
  };
}

for (const [model, thinking, effort] of [
  ["hy4-flash", "off", "none"],
  ["hy4", "high", "high"],
]) {
  test(`worker can submit a result using ${model} with thinking ${thinking}`, () => {
    const cwd = mkdtempSync(join(tmpdir(), "mira-pi-test-"));
    try {
      const preload = `data:text/javascript,${encodeURIComponent(`(${mockOpenCode})()`)}`;
      const worker = fileURLToPath(new URL("worker.js", import.meta.url));
      const input = {
        type: "start",
        model,
        thinking_level: thinking,
        cwd,
        session_dir: join(cwd, "sessions"),
        agent_dir: join(cwd, "agent"),
        messages: [
          { role: "system", content: "Mira test instructions" },
          { role: "user", content: "Submit the test result." },
        ],
        result_tool: "submit_result",
        tools: [
          {
            function: {
              name: "submit_result",
              parameters: {
                type: "object",
                properties: { result: { type: "string" } },
                required: ["result"],
              },
            },
          },
        ],
      };
      const child = spawnSync(process.execPath, ["--import", preload, worker], {
        cwd,
        env: {
          ...process.env,
          OPENCODE_API_KEY: "test-key",
          MIRA_TEST_MODEL: model,
          MIRA_TEST_EFFORT: effort,
        },
        input: `${JSON.stringify(input)}\n`,
        encoding: "utf8",
        timeout: 10_000,
      });
      assert.ifError(child.error);
      assert.equal(child.status, 0, `${child.stdout}\n${child.stderr}`);
      const done = child.stdout
        .trim()
        .split("\n")
        .map((line) => JSON.parse(line))
        .at(-1);
      assert.equal(done.type, "done");
      assert.deepEqual(JSON.parse(done.result), { result: "ok" });
      assert.equal(done.usage.total, 30);
    } finally {
      rmSync(cwd, { recursive: true, force: true });
    }
  });
}

test("worker lists the models it supports", () => {
  const worker = fileURLToPath(new URL("worker.js", import.meta.url));
  const child = spawnSync(process.execPath, [worker, "--list-models"], {
    encoding: "utf8",
    timeout: 10_000,
  });
  assert.ifError(child.error);
  assert.equal(child.status, 0, child.stderr);
  const ids = JSON.parse(child.stdout).map(({ id }) => id);
  assert.ok(ids.includes("hy4") && ids.includes("hy4-flash"));
});
