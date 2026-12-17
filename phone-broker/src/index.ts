// Enso phone broker: the public address a voice provider calls, relaying to an Enso
// installation that dials in. One Durable Object per agent holds that agent's key hashes,
// its latest briefing, and its link socket. The protocol is Enso's docs/phone.md.
import { DurableObject, env, exports } from "cloudflare:workers";

const TOOL_TIMEOUT_MS = 20_000;
const TOOLS = new Set(["status", "ticket", "ask", "result"]);
const AGENT_NAME = /^[a-z0-9][a-z0-9-]{0,39}$/;

type Caller = { name: string; briefing: string; first_message: string };
type Keys = { link: string; webhook: string };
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

	async register(keys: Keys): Promise<void> {
		await this.ctx.storage.put("keys", {
			link: await sha256(keys.link),
			webhook: await sha256(keys.webhook),
		});
	}

	async allows(kind: keyof Keys, presented: string): Promise<boolean> {
		const keys = await this.ctx.storage.get<Keys>("keys");
		return Boolean(keys && presented && sameDigest(keys[kind], await sha256(presented)));
	}

	// The installation's link. Authorization is checked by the Worker before forwarding.
	async fetch(): Promise<Response> {
		for (const old of this.ctx.getWebSockets()) old.close(1012, "replaced by a newer link");
		const pair = new WebSocketPair();
		this.ctx.acceptWebSocket(pair[1]);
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

		// PUT /admin/a/<agent>  {link, webhook}: register or rotate an agent's keys.
		if (parts[0] === "admin" && parts[1] === "a" && parts.length === 3) {
			if (request.method !== "PUT") return refuse(405);
			if (!env.ADMIN_TOKEN || !sameDigest(await sha256(bearer), await sha256(env.ADMIN_TOKEN))) {
				return refuse(401);
			}
			const keys = await body(request);
			if (!AGENT_NAME.test(parts[2]!) || !text(keys.link) || !text(keys.webhook)) {
				return refuse(400);
			}
			await exports.Agent.getByName(parts[2]!).register({
				link: text(keys.link),
				webhook: text(keys.webhook),
			});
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

		// The voice provider's webhooks carry the agent's webhook secret in a header.
		if (request.method !== "POST") return refuse(405);
		if (!(await agent.allows("webhook", request.headers.get("x-phone-secret") ?? ""))) {
			return refuse(401);
		}
		const payload = await body(request);
		if (route === "start") return json(await agent.start(text(payload.caller_id)));
		if (parts[2] === "tool" && parts.length === 4 && TOOLS.has(parts[3]!)) {
			return json(await agent.tool(parts[3]!, JSON.stringify(payload)));
		}
		return refuse(404);
	},
} satisfies ExportedHandler;
