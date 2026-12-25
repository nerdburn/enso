import { cloudflareTest } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vite-plus";

export default defineConfig({
	plugins: [
		cloudflareTest({
			config: true,
			// A fixed value, so the suite does not depend on a local .dev.vars file.
			miniflare: { bindings: { ADMIN_TOKEN: "test-admin" } },
		}),
	],
});
