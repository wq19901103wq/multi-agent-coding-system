// Return public model IDs and a host-local marker, never the Pi credential.
import { createHmac } from "node:crypto";
import { readFileSync, realpathSync } from "node:fs";
import { pathToFileURL } from "node:url";

const provider = "deepseek";
const origins = new Set(["https://api.deepseek.com", "https://api.deepseek.com/v1"]);

async function catalog(binary) {
  const salt = readFileSync(0);
  if (salt.length !== 32) throw Error("Invalid catalog scope key");
  const sdk = new URL("./index.js", pathToFileURL(realpathSync(binary)));
  const { AuthStorage, ModelRegistry } = await import(sdk.href);
  const auth = AuthStorage.create();
  const registry = ModelRegistry.create(auth);
  const models = registry.getAll().filter(row => row.provider === provider);
  if (registry.getError() || !models.length ||
      models.some(row => !origins.has(row.baseUrl.replace(/\/+$/, "")))) {
    throw Error("Unverified Pi endpoint");
  }

  // An inherited DEEPSEEK_API_KEY can belong to a different billing channel.
  const credential = auth.get(provider);
  if (credential?.type !== "api_key" || !credential.key || credential.key === "DEEPSEEK_API_KEY") {
    throw Error("No explicit Pi account");
  }
  const key = await registry.getApiKeyForProvider(provider);
  if (!key || key === process.env.DEEPSEEK_API_KEY) throw Error("Ambiguous credential");
  const response = await fetch("https://api.deepseek.com/models", {
    headers: { Authorization: "Bearer " + key },
    redirect: "error",
    signal: AbortSignal.timeout(12000),
  });
  if (!response.ok) throw Error("Catalog unavailable");
  const scope = createHmac("sha256", salt).update("pi:deepseek\0").update(key).digest("hex").slice(0, 32);
  return { models: (await response.json()).data.map(row => row.id), scope };
}

try {
  console.log(JSON.stringify(await catalog(process.argv[2])));
} catch {
  // Do not forward errors from authentication commands, headers or provider bodies.
  process.exitCode = 1;
}
