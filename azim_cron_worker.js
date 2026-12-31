// azim_cron_worker.js - Cloudflare Worker that starts the book-video workflow on GitHub at exact times.
// Why: GitHub's own schedule is unreliable (since Nov 3 only ~1 run per day arrived, and it keeps drifting later).
// A Cloudflare Cron Trigger fires on time. The bot has a guard (max 2 videos per Iran day, 4 hours apart), so an
// extra start is harmless: it exits at once without spending Gemini/Cloudflare quota.
//
// Secrets (Worker -> Settings -> Variables and Secrets):  GITHUB_TOKEN  (fine-grained token, only this repo, Actions: read and write)
// Cron Triggers (UTC): 30 3 * * *   and   30 10 * * *     (= 07:00 and 14:00 Iran; the video is posted at 08:00 and 15:00)
//                      optional backup: 10 5 * * *  and  10 12 * * *

const BOOK = { repo: "63hektor-droid/azim_books_bot", workflow: "azim-book-video.yml", inputs: { from_clock: "1" } };
// Gift bot: full scan every 15 minutes; in between, a short reply run only when a message is waiting
// (needs the Worker secret GIFT_BOT_TOKEN, used to peek without consuming the message). GITHUB_TOKEN must also have the azim_gift_scout repo (Actions: read and write).
const GIFT = { repo: "63hektor-droid/azim_gift_scout", workflow: "azim_gift_scout.yml", inputs: { mode: "run" } };
const GIFT_CRON = "* * * * *";
const GIFT_REPLY = { ...GIFT, inputs: { mode: "reply" } };

async function messageWaiting(token) {
  // no offset: Telegram keeps the message for the bot itself
  const api = `https://api.telegram.org/bot${token}`;
  const r = await fetch(`${api}/getUpdates?limit=20&timeout=0`);
  const data = await r.json();
  if (!data.ok) return false;
  // a pressed button is confirmed at once: the bot itself starts too late for that
  await Promise.all(data.result.filter((u) => u.callback_query).map((u) => fetch(`${api}/answerCallbackQuery`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ callback_query_id: u.callback_query.id, text: "ثبت شد؛ جواب کمی بعد می‌آید" }),
  })));
  return Boolean(data.result.length);
}

async function busy(env, job) {
  const r = await fetch(`https://api.github.com/repos/${job.repo}/actions/workflows/${job.workflow}/runs?per_page=5`, {
    headers: {
      "Authorization": `Bearer ${env.GITHUB_TOKEN}`,
      "Accept": "application/vnd.github+json",
      "User-Agent": "azim-cron-worker",
    },
  });
  if (!r.ok) return true;
  return (await r.json()).workflow_runs.some((run) => run.status !== "completed");
}

async function giftTick(env, time) {
  if (new Date(time).getUTCMinutes() % 15 === 0) return startWorkflow(env, GIFT);
  if (env.GIFT_BOT_TOKEN && await messageWaiting(env.GIFT_BOT_TOKEN) && !(await busy(env, GIFT))) {
    return startWorkflow(env, GIFT_REPLY);
  }
}

// Market bot (gold and bitcoin): a scan every 5 minutes; a reply run when a message is waiting.
// Needs the Worker secret MARKET_BOT_TOKEN. The busy check comes first, because a running job is
// already reading the messages and a second reader would interrupt it.
const MARKET = { repo: "63hektor-droid/azim_books_bot", workflow: "azim-market.yml", inputs: { mode: "scan" } };
const MARKET_REPLY = { ...MARKET, inputs: { mode: "reply" } };

async function marketTick(env, time) {
  if (!env.MARKET_BOT_TOKEN) return;
  if (await busy(env, MARKET)) return;
  if (await messageWaiting(env.MARKET_BOT_TOKEN)) return startWorkflow(env, MARKET_REPLY);
  if (new Date(time).getUTCMinutes() % 5 === 1) return startWorkflow(env, MARKET);
}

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
    if (controller.cron === GIFT_CRON) {
      ctx.waitUntil(giftTick(env, controller.scheduledTime));
      ctx.waitUntil(marketTick(env, controller.scheduledTime));
    } else {
      ctx.waitUntil(startWorkflow(env, BOOK));
    }
  },
  // no public trigger: anybody who knew the address could otherwise start runs. Test from the dashboard instead
  // (Worker -> Settings -> Triggers -> Cron Triggers -> "Trigger scheduled event" or Workers "Test scheduled").
  async fetch() {
    return new Response("azim cron worker is alive", { status: 200 });
  },
};
