import { createApp } from "./app.js";
import { createMailer, createPool } from "./auth.js";

// Render injects the externally reachable HTTPS URL at runtime.
if (process.env.RENDER_EXTERNAL_URL && !process.env.APP_URL) {
  process.env.APP_URL = process.env.RENDER_EXTERNAL_URL;
}
if (process.env.APP_URL && !process.env.CORS_ORIGINS) {
  process.env.CORS_ORIGINS = process.env.APP_URL;
}
if (process.env.CACHE_SERVICE_HOSTPORT && !process.env.CACHE_SERVICE_URL) {
  process.env.CACHE_SERVICE_URL = `http://${process.env.CACHE_SERVICE_HOSTPORT}`;
}
const port = Number(process.env.PORT || 8000);
const pool = createPool();
if (!pool) console.warn("[server] DATABASE_URL is not set: login is disabled and the movie app stays locked.");
const mailer = createMailer();
if (mailer.mode === "disabled") console.warn("[server] SMTP is not configured: local-account verification and reset email unavailable; Firebase sign-in remains enabled.");
if (mailer.mode === "console") console.warn("[server] SMTP_HOST is not set: emails are printed here instead of being sent.");

const app = createApp({ pool, mailer });
app.listen(port, process.env.MOVIE_SHELF_BIND || "127.0.0.1", () => console.log(`Movie shelf Express layer listening on http://localhost:${port}`));
