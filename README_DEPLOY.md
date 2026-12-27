# Ajose Health — Deploy online (Render + Neon, free, no card)

You will do three quick things: make a free cloud database (Neon), put this
code on GitHub, then connect it to Render. About 15 minutes.

## 1. Create the free database (Neon — no card)
1. Go to https://neon.tech and sign up (you can use "Continue with Google"/GitHub).
2. Create a project (any name, e.g. "ajose"). It creates a database for you.
3. Open the project's **Connection string** and copy it. It looks like:
   `postgresql://user:password@ep-xxxx.neon.tech/dbname?sslmode=require`
   Keep this — it is your DATABASE_URL.

## 2. Put this code on GitHub
1. On https://github.com create a new repository (Private is fine), e.g. `ajose-health`.
2. Upload all the files in this folder to it (GitHub lets you drag-and-drop with
   "Add file → Upload files"), or push with git.

## 3. Deploy on Render (no card for the free web service)
1. Go to https://render.com and sign up with **GitHub**.
2. Click **New → Web Service**, pick your `ajose-health` repo.
3. Render reads `render.yaml` automatically. If it asks, confirm:
   - Build command: `pip install -r requirements.txt`
   - Start command: `waitress-serve --listen=0.0.0.0:$PORT wsgi:app`
   - Plan: Free
4. In **Environment**, add/confirm:
   - `DATABASE_URL` = the Neon connection string from step 1.
   - `SECRET_KEY` = leave Render to generate it (or type any long random text).
5. Click **Create Web Service**. Wait for the build to finish (a few minutes).

## 4. First sign-in
- Open the Render URL (like `https://ajose-health.onrender.com`).
- Sign in with **admin / 0000**. It will ask you to set an email and a new
  password. Then create your staff in Users.

## Notes
- Free Render web services sleep after 15 minutes idle and wake on the next
  visit (first open takes ~30s). Neon free has no card and does not expire.
- Uploaded files (test-result PDFs, a custom logo) are not kept across redeploys
  on the free plan — the built-in logo and all typed data are safe in the
  database. Tell me if you need uploads to persist and I will add file storage.
