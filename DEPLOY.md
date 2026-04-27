# Deploying ReplyPH Demo to Railway

## Prerequisites
- GitHub account
- Railway account (free, sign up at railway.app)
- Anthropic API key with spend cap set

## Step 1: Push code to GitHub
1. Create a new private repo on GitHub
2. In your project folder:

   ```bash
   git init
   git add .
   git commit -m "Initial commit"
   git branch -M main
   git remote add origin YOUR_REPO_URL
   git push -u origin main
   ```

## Step 2: Create Railway project
1. Go to railway.app, sign in with GitHub
2. Click "New Project" → "Deploy from GitHub repo"
3. Select your repo, click "Deploy Now"
4. Railway will start building. The first build takes ~3 minutes.

## Step 3: Add environment variables
In Railway → your project → Variables tab, add:

| Key | Value |
|---|---|
| ANTHROPIC_API_KEY | (your real key) |
| ALLOWED_ORIGINS | https://YOUR-RAILWAY-DOMAIN.up.railway.app |
| DAILY_SPEND_CAP_USD | 5 |
| ENVIRONMENT | production |
| LOG_LEVEL | INFO |

(You'll know the Railway domain after Step 4.)

## Step 4: Generate a public domain
1. In Railway → Settings → Networking → click "Generate Domain"
2. Copy the URL (e.g., `replyph-demo.up.railway.app`)
3. Go BACK to Variables and update `ALLOWED_ORIGINS` to that URL with `https://`
4. Click "Redeploy" to apply the new CORS config

## Step 5: Verify deployment
Visit `https://YOUR-DOMAIN.up.railway.app/api/health` — you should see the JSON health response.

Visit `https://YOUR-DOMAIN.up.railway.app/` — the demo should load.

## Step 6: Test like a prospect
Open the URL on your phone (different network, like mobile data) and run through:
- Chat → real Taglish reply
- Generate briefing → works after 3 messages
- AI Secretary → works
- Open DevTools → no errors

## Troubleshooting
- **502 Bad Gateway** → check Railway logs, usually a Python import error
- **"ANTHROPIC_API_KEY not set"** → environment variable wasn't saved, re-add and redeploy
- **CORS errors in browser console** → `ALLOWED_ORIGINS` doesn't match the Railway URL exactly (https + no trailing slash)
- **"Production refuses wildcard…" RuntimeError on boot** → you set `ENVIRONMENT=production` but left `ALLOWED_ORIGINS` as `*` or empty. Set it to the exact deployed origin.
- **Demo loads but AI never replies** → check Railway logs for the actual API error

## Updating the deploy
Just `git push` to main. Railway auto-redeploys.

## Costs
- **Railway free tier**: 500 hours/month execution + 1 GB RAM. A demo running 24/7 uses ~720 hours/month, so you'll either need to sleep it OR upgrade ($5/month) once you get a paying client.
- **Anthropic spend**: estimated $0.50–$2 per 100 prospect demos. Watch your usage at console.anthropic.com.
