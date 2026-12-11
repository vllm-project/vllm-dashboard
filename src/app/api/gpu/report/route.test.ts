import assert from "node:assert/strict";
import test from "node:test";
import { NextRequest } from "next/server";

import { POST } from "./route";

const endpoint = "http://localhost/api/gpu/report";

function request(
  body: string,
  headers: Record<string, string> = {},
): NextRequest {
  return new NextRequest(endpoint, {
    method: "POST",
    body,
    headers: { "content-type": "application/json", ...headers },
  });
}

function preserveGpuEnvironment() {
  const secret = process.env.GPU_REPORT_SECRET;
  const maxBytes = process.env.GPU_REPORT_MAX_BYTES;
  return () => {
    if (secret === undefined) delete process.env.GPU_REPORT_SECRET;
    else process.env.GPU_REPORT_SECRET = secret;
    if (maxBytes === undefined) delete process.env.GPU_REPORT_MAX_BYTES;
    else process.env.GPU_REPORT_MAX_BYTES = maxBytes;
  };
}

test("GPU report route fails closed when its secret is not configured", async () => {
  const restore = preserveGpuEnvironment();
  try {
    delete process.env.GPU_REPORT_SECRET;
    const response = await POST(request("{}"));
    assert.equal(response.status, 503);
    assert.deepEqual(await response.json(), {
      error: "GPU report ingestion is not configured",
    });
  } finally {
    restore();
  }
});

test("GPU report route authenticates before inspecting the body", async () => {
  const restore = preserveGpuEnvironment();
  try {
    process.env.GPU_REPORT_SECRET = "correct-secret";
    const response = await POST(
      request("not-json", { authorization: "Bearer wrong-secret" }),
    );
    assert.equal(response.status, 401);
  } finally {
    restore();
  }
});

test("GPU report route validates media type and encoding", async () => {
  const restore = preserveGpuEnvironment();
  try {
    process.env.GPU_REPORT_SECRET = "secret";
    const auth = { authorization: "Bearer secret" };
    const wrongType = await POST(
      request("{}", { ...auth, "content-type": "text/plain" }),
    );
    const compressed = await POST(
      request("{}", { ...auth, "content-encoding": "gzip" }),
    );
    assert.equal(wrongType.status, 415);
    assert.equal(compressed.status, 415);
  } finally {
    restore();
  }
});

test("GPU report route enforces its byte limit while reading the stream", async () => {
  const restore = preserveGpuEnvironment();
  try {
    process.env.GPU_REPORT_SECRET = "secret";
    process.env.GPU_REPORT_MAX_BYTES = "32";
    const response = await POST(
      request(JSON.stringify({ padding: "x".repeat(64) }), {
        authorization: "Bearer secret",
      }),
    );
    assert.equal(response.status, 413);
  } finally {
    restore();
  }
});

test("GPU report route returns a validation error for malformed JSON", async () => {
  const restore = preserveGpuEnvironment();
  try {
    process.env.GPU_REPORT_SECRET = "secret";
    delete process.env.GPU_REPORT_MAX_BYTES;
    const response = await POST(
      request("not-json", { authorization: "Bearer secret" }),
    );
    assert.equal(response.status, 400);
    assert.deepEqual(await response.json(), {
      error: "Invalid GPU report",
      detail: "payload must be valid JSON",
    });
  } finally {
    restore();
  }
});

test("GPU report route rejects malformed fault fields before storing", async () => {
  const restore = preserveGpuEnvironment();
  try {
    process.env.GPU_REPORT_SECRET = "secret";
    delete process.env.GPU_REPORT_MAX_BYTES;
    const response = await POST(
      request(
        JSON.stringify({
          hostname: "h200-ci-2",
          gpus: [],
          reporter_status: "degraded",
          last_error: "nvidia-smi failed",
          xids: [{ bus_id: "0000:7f:00", xid: "48", at: "2026-10-11T00:00:00Z", message: "" }],
        }),
        { authorization: "Bearer secret" },
      ),
    );
    assert.equal(response.status, 400);
    assert.match((await response.json()).detail, /xids\[0\]\.xid/);
  } finally {
    restore();
  }
});

test("GPU report route rejects invalid gpu allocations before storing", async () => {
  const restore = preserveGpuEnvironment();
  try {
    process.env.GPU_REPORT_SECRET = "secret";
    delete process.env.GPU_REPORT_MAX_BYTES;
    const response = await POST(
      request(
        JSON.stringify({
          hostname: "gpu-shared-1",
          gpus: [
            {
              index: 0,
              name: "NVIDIA B200",
              gpu_util: 50,
              mem_used_mb: 40000,
              mem_total_mb: 184320,
              allocations: [
                {
                  allocation_key: "job-1",
                  kind: "public",
                  pipeline: "private-pipeline",
                  build_number: 99,
                  job_uuid: "job-1",
                  job_url: "https://buildkite.com/vllm/private-pipeline/builds/99#job-1",
                  mem_quota_mb: 40960,
                  mem_used_mb: 40000,
                },
              ],
            },
          ],
          reporter_status: "ok",
        }),
        { authorization: "Bearer secret" },
      ),
    );
    assert.equal(response.status, 400);
    assert.match((await response.json()).detail, /pipeline/);
  } finally {
    restore();
  }
});

test("GPU report route validates a valid allocations report up to storage", async () => {
  const restore = preserveGpuEnvironment();
  const prevDbUrl = process.env.DATABASE_URL;
  try {
    process.env.GPU_REPORT_SECRET = "secret";
    delete process.env.GPU_REPORT_MAX_BYTES;
    delete process.env.DATABASE_URL;
    const response = await POST(
      request(
        JSON.stringify({
          hostname: "gpu-shared-1",
          gpus: [
            {
              index: 0,
              name: "NVIDIA B200",
              gpu_util: 50,
              mem_used_mb: 40000,
              mem_total_mb: 184320,
              allocations: [
                {
                  allocation_key: "job-1",
                  kind: "public",
                  pod_name: "buildkite-job-1-abc",
                  pipeline: "ci",
                  build_number: 110001,
                  job_uuid: "job-1",
                  job_url: "https://buildkite.com/vllm/ci/builds/110001#job-1",
                  queue: "b200-k8s-hami",
                  mem_quota_mb: 40960,
                  mem_used_mb: 32000,
                },
              ],
            },
          ],
          reporter_status: "ok",
        }),
        { authorization: "Bearer secret" },
      ),
    );
    // Passes auth + schema validation (not 400/401/413/415) and reaches DB storage.
    assert.equal(response.status, 503);
  } finally {
    if (prevDbUrl === undefined) delete process.env.DATABASE_URL;
    else process.env.DATABASE_URL = prevDbUrl;
    restore();
  }
});
