import { exports } from "cloudflare:workers";
import { expect, it } from "vite-plus/test";

const BASE = "https://broker.test";
const NUMBER = "+16045550123";

function call(path: string, init: RequestInit = {}): Promise<Response> {
	return exports.default.fetch(new Request(`${BASE}${path}`, init));
}

function webhook(
	agent: string,
	route: string,
	payload: unknown,
	secret = "hook",
): Promise<Response> {
	return call(`/a/${agent}/${route}`, {
		method: "POST",
		headers: { "x-phone-secret": secret, "content-type": "application/json" },
		body: JSON.stringify(payload),
	});
}

async function register(agent: string): Promise<void> {
	const response = await call(`/admin/a/${agent}`, {
		method: "PUT",
		headers: { authorization: "Bearer test-admin" },
		body: JSON.stringify({ link: "link", webhook: "hook" }),
	});
	expect(response.status).toBe(200);
}

async function link(agent: string, token = "link"): Promise<Response> {
	return call(`/a/${agent}/link`, {
		headers: { upgrade: "websocket", authorization: `Bearer ${token}` },
	});
}

it("registers an agent only with the admin token", async () => {
	const refused = await call("/admin/a/ali", {
		method: "PUT",
		headers: { authorization: "Bearer wrong" },
		body: JSON.stringify({ link: "link", webhook: "hook" }),
	});
	expect(refused.status).toBe(401);
});

it("refuses webhooks and links without the agent's own secrets", async () => {
	await register("secrets");
	expect((await webhook("secrets", "start", { caller_id: NUMBER }, "wrong")).status).toBe(401);
	expect((await webhook("unregistered", "start", { caller_id: NUMBER })).status).toBe(401);
	expect((await link("secrets", "wrong")).status).toBe(401);
});

it("opens a call from the briefing the installation sent", async () => {
	await register("briefed");
	const before = (await (await webhook("briefed", "start", { caller_id: NUMBER })).json()) as any;
	expect(before.dynamic_variables.caller_known).toBe("unknown");

	const socket = (await link("briefed")).webSocket!;
	socket.accept();
	socket.send(
		JSON.stringify({
			type: "briefing",
			callers: {
				[NUMBER]: { name: "Shawn", briefing: "Workspace default.", first_message: "Hi Shawn." },
			},
		}),
	);
	await expect
		.poll(async () => {
			const started = (await (
				await webhook("briefed", "start", { caller_id: NUMBER })
			).json()) as any;
			return started.dynamic_variables;
		})
		.toEqual({ caller_known: "yes", caller_name: "Shawn", briefing: "Workspace default." });

	const known = (await (await webhook("briefed", "start", { caller_id: NUMBER })).json()) as any;
	expect(known.type).toBe("conversation_initiation_client_data");
	expect(known.conversation_config_override.agent.first_message).toBe("Hi Shawn.");

	const stranger = (await (
		await webhook("briefed", "start", { caller_id: "+16045559999" })
	).json()) as any;
	expect(stranger.dynamic_variables.caller_known).toBe("no");
	socket.close();
});

it("relays a tool to the installation and returns its result", async () => {
	await register("relay");
	const socket = (await link("relay")).webSocket!;
	socket.accept();
	socket.addEventListener("message", (event) => {
		const request = JSON.parse(event.data as string);
		expect(request).toMatchObject({
			type: "tool",
			tool: "ticket",
			caller: NUMBER,
			call: "conv_1",
			args: { ref: "EN-001" },
		});
		socket.send(
			JSON.stringify({ type: "result", id: request.id, result: { ok: true, text: "EN-001: Fix" } }),
		);
	});
	const response = await webhook("relay", "tool/ticket", {
		caller_id: NUMBER,
		conversation_id: "conv_1",
		ref: "EN-001",
	});
	expect(await response.json()).toEqual({ ok: true, text: "EN-001: Fix" });
	socket.close();
});

it("says the assistant is offline when no installation is linked", async () => {
	await register("offline");
	const response = await webhook("offline", "tool/status", { caller_id: NUMBER });
	expect(await response.json()).toEqual({
		ok: false,
		error: "The assistant is offline right now.",
	});
	expect((await webhook("offline", "tool/shell", { caller_id: NUMBER })).status).toBe(404);
});

const ENDED = {
	type: "post_call_transcription",
	data: {
		conversation_id: "conv_9",
		metadata: {
			start_time_unix_secs: 1_797_000_000,
			call_duration_secs: 95,
			phone_call: { external_number: NUMBER },
		},
		analysis: { call_summary_title: "Launch date", transcript_summary: "Agreed on Friday." },
		transcript: [
			{ role: "agent", message: "Hi Shawn." },
			{ role: "user", message: "Move the launch to Friday." },
			{ role: "agent", message: null },
		],
	},
};

async function addRecordKey(agent: string): Promise<void> {
	const response = await call(`/admin/a/${agent}`, {
		method: "PUT",
		headers: { authorization: "Bearer test-admin" },
		body: JSON.stringify({ record: "tape" }),
	});
	expect(response.status).toBe(200);
}

it("holds a finished call until the installation records it", async () => {
	await register("ended");
	expect((await webhook("ended", "ended", ENDED, "tape")).status).toBe(401);
	await addRecordKey("ended");
	expect((await webhook("ended", "ended", ENDED, "hook")).status).toBe(401);
	expect((await webhook("ended", "ended", ENDED, "tape")).status).toBe(200);
	// Adding the record key kept the others.
	expect((await webhook("ended", "start", { caller_id: NUMBER })).status).toBe(200);

	const received = (socket: WebSocket) =>
		new Promise<any>((resolve) =>
			socket.addEventListener("message", (event) => resolve(JSON.parse(event.data as string)), {
				once: true,
			}),
		);
	const first = (await link("ended")).webSocket!;
	const held = received(first);
	first.accept();
	expect(await held).toEqual({
		type: "call",
		call: "conv_9",
		caller: NUMBER,
		started: 1_797_000_000,
		seconds: 95,
		title: "Launch date",
		summary: "Agreed on Friday.",
		turns: [
			{ role: "agent", text: "Hi Shawn." },
			{ role: "caller", text: "Move the launch to Friday." },
		],
	});
	first.send(JSON.stringify({ type: "recorded", call: "conv_9" }));
	// A tool round trip proves the acknowledgement was handled before the next link.
	first.addEventListener("message", (event) => {
		const request = JSON.parse(event.data as string);
		first.send(JSON.stringify({ type: "result", id: request.id, result: { ok: true } }));
	});
	await webhook("ended", "tool/status", { caller_id: NUMBER });

	const second = (await link("ended")).webSocket!;
	const types: string[] = [];
	second.addEventListener("message", (event) => {
		const request = JSON.parse(event.data as string);
		types.push(request.type);
		if (request.type === "tool") {
			second.send(JSON.stringify({ type: "result", id: request.id, result: { ok: true } }));
		}
	});
	second.accept();
	await webhook("ended", "tool/status", { caller_id: NUMBER });
	expect(types).toEqual(["tool"]);
	second.close();
});
