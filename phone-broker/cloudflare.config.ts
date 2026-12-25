import { bindings, defineConfig, exports } from "cf/config";
import * as entrypoint from "./src/index.ts" with { type: "cf-worker" };

export default defineConfig({
	worker: {
		name: "enso-phone-broker",
		compatibilityDate: "2026-12-08",
		entrypoint,
		env: {
			// Authorizes registering an agent's keys. Set with the deploy's secrets file.
			ADMIN_TOKEN: bindings.secret(),
		},
		exports: {
			Agent: exports.durableObject({ storage: "sqlite" }),
		},
	},
});
