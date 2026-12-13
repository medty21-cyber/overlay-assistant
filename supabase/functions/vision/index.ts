// Holds OPENAI_API_KEY as a Supabase secret. The desktop app never sees that key.
// Deploy this function with the name "vision" and leave JWT verification on.

const OPENAI_API_KEY = Deno.env.get("OPENAI_API_KEY") ?? "";
const SUPABASE_URL = Deno.env.get("SUPABASE_URL") ?? "";
const SUPABASE_ANON_KEY = Deno.env.get("SUPABASE_ANON_KEY") ?? "";
const ALLOWED_MODELS = new Set(["gpt-4o-mini", "gpt-4o"]);

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, apikey, content-type",
};

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") {
    return new Response("ok", { headers: CORS });
  }

  if (!OPENAI_API_KEY) {
    return json({ error: "OPENAI_API_KEY is not set on the Supabase project." }, 500);
  }

  const authHeader = req.headers.get("Authorization") ?? "";
  if (!authHeader.toLowerCase().startsWith("bearer ")) {
    return json({ error: "Sign in required." }, 401);
  }
  const userRes = await fetch(`${SUPABASE_URL}/auth/v1/user`, {
    headers: { Authorization: authHeader, apikey: SUPABASE_ANON_KEY },
  });
  if (!userRes.ok) {
    return json({ error: "Sign in required." }, 401);
  }

  let body: { model?: string; messages?: unknown };
  try {
    body = await req.json();
  } catch {
    return json({ error: "Expected a JSON body." }, 400);
  }

  const model = ALLOWED_MODELS.has(body.model ?? "") ? body.model : "gpt-4o-mini";
  const openai = await fetch("https://api.openai.com/v1/chat/completions", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${OPENAI_API_KEY}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model,
      messages: body.messages,
      stream: true,
    }),
  });

  if (!openai.ok || openai.body === null) {
    const detail = await openai.text();
    if (openai.status === 401 || detail.includes("invalid_api_key")) {
      return json(
        { error: "OpenAI rejected the key saved in the OPENAI_API_KEY secret." },
        500,
      );
    }
    return json({ error: detail.slice(0, 500) || "OpenAI request failed." }, openai.status);
  }

  return new Response(openai.body, {
    status: 200,
    headers: {
      ...CORS,
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache",
    },
  });
});

function json(payload: { error: string }, status: number): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { ...CORS, "Content-Type": "application/json" },
  });
}
