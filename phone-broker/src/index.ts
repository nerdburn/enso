// Enso phone broker: the public address a voice provider calls, relaying to an Enso
// installation that dials in. One Durable Object per agent holds that agent's key hashes,
// its latest briefing, and its link socket. The protocol is Enso's docs/phone.md.
import { DurableObject, env, exports } from "cloudflare:workers";

const TOOL_TIMEOUT_MS = 20_000;
const TOOLS = new Set(["status", "ticket", "ask", "result"]);
const AGENT_NAME = /^[a-z0-9][a-z0-9-]{0,39}$/;
const KEYS = ["link", "webhook", "record"] as const;
const KEPT_CALLS = 20; // finished calls held for an installation that is offline
const TURN_CHARS = 2000;
const CALL_CHARS = 200_000;

type Caller = { name: string; briefing: string; first_message: string };
type Keys = Partial<Record<(typeof KEYS)[number], string>>;
type Json = Record<string, unknown>;

async function sha256(text: string): Promise<string> {
	const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
	return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

// Both sides are fixed-length hex digests, so the comparison leaks nothing about the secret.
function sameDigest(left: string, right: string): boolean {
	if (left.length !== right.length) return false;
	let difference = 0;
	for (let index = 0; index < left.length; index++) {
		difference |= left.charCodeAt(index) ^ right.charCodeAt(index);
	}
	return difference === 0;
}

function text(value: unknown): string {
	return typeof value === "string" ? value : "";
}

async function body(request: Request): Promise<Json> {
	try {
		const parsed: unknown = await request.json();
		return parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)
			? (parsed as Json)
			: {};
	} catch {
		return {};
	}
}

export class Agent extends DurableObject {
	// Tool requests waiting on the installation. A waiting request keeps the object in
	// memory, so these never need to survive hibernation.
	private waiting = new Map<string, (result: Json) => void>();

	// Sets the keys given and keeps the rest, so one can be added or rotated alone.
	async register(keys: Keys): Promise<void> {
		const stored = (await this.ctx.storage.get<Keys>("keys")) ?? {};
		for (const kind of KEYS) {
			if (keys[kind]) stored[kind] = await sha256(keys[kind]);
		}
		await this.ctx.storage.put("keys", stored);
	}

	async allows(kind: keyof Keys, presented: string): Promise<boolean> {
		const expected = (await this.ctx.storage.get<Keys>("keys"))?.[kind];
		return Boolean(expected && presented && sameDigest(expected, await sha256(presented)));
	}

	// The installation's link. Authorization is checked by the Worker before forwarding.
	async fetch(): Promise<Response> {
		for (const old of this.ctx.getWebSockets()) old.close(1012, "replaced by a newer link");
		const pair = new WebSocketPair();
		this.ctx.acceptWebSocket(pair[1]);
		// Calls that ended while the installation was away.
		for (const call of (await this.ctx.storage.list<string>({ prefix: "call:" })).values()) {
			pair[1].send(call);
		}
		return new Response(null, { status: 101, webSocket: pair[0] });
	}

	async webSocketMessage(_socket: WebSocket, message: string | ArrayBuffer): Promise<void> {
		if (typeof message !== "string") return;
		let parsed: Json;
		try {
			parsed = JSON.parse(message) as Json;
		} catch {
			return;
		}
		if (parsed.type === "briefing" && parsed.callers && typeof parsed.callers === "object") {
			await this.ctx.storage.put("callers", parsed.callers);
		} else if (parsed.type === "recorded" && text(parsed.call)) {
			await this.ctx.storage.delete(`call:${text(parsed.call)}`);
		} else if (parsed.type === "result") {
			const resolve = this.waiting.get(text(parsed.id));
			const result = parsed.result;
			if (resolve && result !== null && typeof result === "object") resolve(result as Json);
		}
	}

	async webSocketClose(socket: WebSocket, code: number): Promise<void> {
		socket.close(code === 1005 || code === 1006 ? 1000 : code);
	}

	// What the voice provider needs to open a call, from the last briefing the installation sent.
	// Returned as JSON text: arbitrary JSON has no useful type across the object's RPC boundary.
	async start(callerId: string): Promise<string> {
		const callers = await this.ctx.storage.get<Record<string, Caller>>("callers");
		const caller = callers?.[callerId];
		let variables = {
			caller_known: "no",
			caller_name: "",
			briefing: "This number is not paired with the assistant. Its tools will refuse.",
		};
		let first = "This number isn't set up to use this line. Goodbye.";
		if (!callers) {
			variables = {
				caller_known: "unknown",
				caller_name: "",
				briefing: "No briefing has arrived yet. Use the status tool.",
			};
			first = "Hi. Give me a moment to check in.";
		} else if (caller) {
			variables = { caller_known: "yes", caller_name: caller.name, briefing: caller.briefing };
			first = caller.first_message;
		}
		return JSON.stringify({
			type: "conversation_initiation_client_data",
			dynamic_variables: variables,
			conversation_config_override: { agent: { first_message: first } },
		});
	}

	// A finished call from the voice provider's post-call webhook, reduced to what the
	// installation records. Held until the installation acknowledges it.
	async ended(body: string): Promise<void> {
		const event = JSON.parse(body) as Json;
		const data = (event.data ?? {}) as Json;
		const id = text(data.conversation_id);
		if (event.type !== "post_call_transcription" || !id) return;
		const metadata = (data.metadata ?? {}) as Json;
		const analysis = (data.analysis ?? {}) as Json;
		const variables = ((data.conversation_initiation_client_data as Json | undefined)
			?.dynamic_variables ?? {}) as Json;
		const turns: { role: string; text: string }[] = [];
		let size = 0;
		for (const turn of Array.isArray(data.transcript) ? (data.transcript as Json[]) : []) {
			const said = text(turn?.message).trim().slice(0, TURN_CHARS);
			if (!said) continue;
			size += said.length;
			if (size > CALL_CHARS) break;
			turns.push({ role: turn.role === "user" ? "caller" : "agent", text: said });
		}
		const call = JSON.stringify({
			type: "call",
			call: id,
			caller:
				text((metadata.phone_call as Json | undefined)?.external_number) ||
				text(variables.system__caller_id),
			started:
				typeof metadata.start_time_unix_secs === "number" ? metadata.start_time_unix_secs : 0,
			seconds: typeof metadata.call_duration_secs === "number" ? metadata.call_duration_secs : 0,
			title: text(analysis.call_summary_title),
			summary: text(analysis.transcript_summary),
			turns,
		});
		const held = [...(await this.ctx.storage.list({ prefix: "call:" })).keys()];
		const excess = held.slice(0, Math.max(0, held.length - KEPT_CALLS + 1));
		if (excess.length) await this.ctx.storage.delete(excess);
		await this.ctx.storage.put(`call:${id}`, call);
		this.ctx.getWebSockets()[0]?.send(call);
	}

	async tool(tool: string, body: string): Promise<string> {
		return JSON.stringify(await this.relay(tool, JSON.parse(body) as Json));
	}

	private async relay(tool: string, request: Json): Promise<Json> {
		const socket = this.ctx.getWebSockets()[0];
		if (!socket) return { ok: false, error: "The assistant is offline right now." };
		const { caller_id, conversation_id, ...args } = request;
		const id = crypto.randomUUID();
		const answer = new Promise<Json>((resolve) => this.waiting.set(id, resolve));
		let timer: ReturnType<typeof setTimeout> | null = null;
		const late = new Promise<Json>((resolve) => {
			timer = setTimeout(
				() => resolve({ ok: false, error: "That took too long. Try again." }),
				TOOL_TIMEOUT_MS,
			);
		});
		try {
			socket.send(
				JSON.stringify({
					type: "tool",
					id,
					tool,
					caller: text(caller_id),
					call: text(conversation_id),
					args,
				}),
			);
			return await Promise.race([answer, late]);
		} finally {
			clearTimeout(timer);
			this.waiting.delete(id);
		}
	}
}

function json(body: string): Response {
	return new Response(body, { headers: { "content-type": "application/json" } });
}

function refuse(status: number): Response {
	return Response.json({ ok: false }, { status });
}

export default {
	async fetch(request: Request): Promise<Response> {
		const parts = new URL(request.url).pathname.split("/").filter(Boolean);
		const bearer = (request.headers.get("authorization") ?? "").replace(/^Bearer /, "");

		// PUT /admin/a/<agent>  {link, webhook, record}: set or rotate any of an agent's keys.
		if (parts[0] === "admin" && parts[1] === "a" && parts.length === 3) {
			if (request.method !== "PUT") return refuse(405);
			if (!env.ADMIN_TOKEN || !sameDigest(await sha256(bearer), await sha256(env.ADMIN_TOKEN))) {
				return refuse(401);
			}
			const given = await body(request);
			const keys: Keys = {};
			for (const kind of KEYS) {
				if (text(given[kind])) keys[kind] = text(given[kind]);
			}
			if (!AGENT_NAME.test(parts[2]!) || !Object.keys(keys).length) return refuse(400);
			await exports.Agent.getByName(parts[2]!).register(keys);
			return Response.json({ ok: true });
		}

		if (parts[0] !== "a" || !parts[1] || !AGENT_NAME.test(parts[1])) return refuse(404);
		const agent = exports.Agent.getByName(parts[1]);
		const route = parts.slice(2).join("/");

		// GET /a/<agent>/link: the installation's WebSocket.
		if (route === "link") {
			if (request.headers.get("upgrade") !== "websocket") return refuse(426);
			if (!(await agent.allows("link", bearer))) return refuse(401);
			return agent.fetch(request);
		}

		if (request.method !== "POST") return refuse(405);
		const secret = request.headers.get("x-phone-secret") ?? "";

		// POST /a/<agent>/ended: the voice provider's post-call webhook, with its own key.
		if (route === "ended") {
			if (!(await agent.allows("record", secret))) return refuse(401);
			await agent.ended(await request.text());
			return Response.json({ ok: true });
		}

		// The voice provider's other webhooks carry the agent's webhook secret.
		if (!(await agent.allows("webhook", secret))) return refuse(401);
		const payload = await body(request);
		if (route === "start") return json(await agent.start(text(payload.caller_id)));
		if (parts[2] === "tool" && parts.length === 4 && TOOLS.has(parts[3]!)) {
			return json(await agent.tool(parts[3]!, JSON.stringify(payload)));
		}
		return refuse(404);
	},
} satisfies ExportedHandler;
