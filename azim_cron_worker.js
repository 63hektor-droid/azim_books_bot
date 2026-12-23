// azim_cron_worker.js - Cloudflare Worker that starts the book-video workflow on GitHub at exact times.
// Why: GitHub's own schedule is unreliable (since Nov 3 only ~1 run per day arrived, and it keeps drifting later).
// A Cloudflare Cron Trigger fires on time. The bot has a guard (max 2 videos per Iran day, 4 hours apart), so an
// extra start is harmless: it exits at once without spending Gemini/Cloudflare quota.
//
// Secrets (Worker -> Settings -> Variables and Secrets):  GITHUB_TOKEN  (fine-grained token, only this repo, Actions: read and write)
// Cron Triggers (UTC): 30 3 * * *   and   30 10 * * *     (= 07:00 and 14:00 Iran; the video is posted at 08:00 and 15:00)
//                      optional backup: 10 5 * * *  and  10 12 * * *

const BOOK = { repo: "63hektor-droid/azim_books_bot", workflow: "azim-book-video.yml", inputs: { from_clock: "1" } };
// Gift bot: every 15 minutes. GITHUB_TOKEN must also have the azim_gift_scout repo (Actions: read and write).
const GIFT = { repo: "63hektor-droid/azim_gift_scout", workflow: "azim_gift_scout.yml", inputs: { mode: "run" } };
const GIFT_CRON = "*/15 * * * *";

async function startWorkflow(env, job) {
  const r = await fetch(`https://api.github.com/repos/${job.repo}/actions/workflows/${job.workflow}/dispatches`, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${env.GITHUB_TOKEN}`,
      "Accept": "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "azim-cron-worker",
    },
    body: JSON.stringify({ ref: "main", inputs: job.inputs }),
  });
  const text = await r.text();
  console.log(`${job.workflow} dispatch status=${r.status} ${text.slice(0, 200)}`);   // 204 = started
  return r.status;
}

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(startWorkflow(env, controller.cron === GIFT_CRON ? GIFT : BOOK));
  },
  // no public trigger: anybody who knew the address could otherwise start runs. Test from the dashboard instead
  // (Worker -> Settings -> Triggers -> Cron Triggers -> "Trigger scheduled event" or Workers "Test scheduled").
  async fetch() {
    return new Response("azim cron worker is alive", { status: 200 });
  },
};
