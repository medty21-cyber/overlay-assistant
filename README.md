# Overlay Assistant

A Windows and Mac assistant that captures the screen, asks OpenAI Vision for a plain-text answer, and can type that answer into the window you click.

The panel stays out of the capture: it hides before a screenshot is taken, then comes back with the streamed reply.

## What you need

- Windows 10 or 11, or macOS
- Python 3.11 or newer
- An OpenAI API key with access to `gpt-4o-mini` and `gpt-4o`

## Setup

From this folder:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Open `.env` and set `OPENAI_API_KEY` if you are the only person using the app. The app reloads that file on every request.

To let other people sign in with an email and password, and to keep your OpenAI key off their computers, follow [Accounts with Supabase](#accounts-with-supabase) instead of putting your key in the copies you give them.

Start it:

```powershell
python main.py
```

Use `pythonw main.py` when you want it running with no console window. Quit from the tray icon.

## Usage

The app sits in the system tray. Open the tray menu for **Show Overlay** and **Quit**. The installed program also has **Update app**, which downloads the latest release, replaces the program, and restarts it. Sign-in and the chosen username stay on the computer. Left-click the icon to show the panel.

| Action | Result |
| --- | --- |
| Alt+S, or Option+S on a Mac | Hide the panel, capture the primary monitor, stream an answer |
| Alt+A, or Option+A on a Mac | Drag a region on the dim crosshair overlay. Esc cancels |
| Esc | Hide the panel when it is focused. Also cancels region select and typing |
| Follow-up box | Ask another question. The original screenshot stays in the conversation |
| Copy | Copy the current answer as plain text |
| Type | Arm click-to-type for the current answer |
| Fast / Smart | `gpt-4o-mini` or `gpt-4o`. Applies to the next request |

The panel is a frameless, always-on-top window, 400px wide, parked at the bottom-right above the taskbar. Drag the top bar to move it. That position lasts until you quit.

A new capture starts a new conversation. You can also ask a question with no screenshot. Follow-ups keep the image, when there is one, and earlier turns. Each question counts toward the daily limit. The panel shows the latest answer. **Type** types that latest answer, not the whole chat. **Auto type**, next to Fast and Smart, opens a paste box. **Type** then types that text and does not send it anywhere.

### Click to type

1. Click **Type**. The main panel hides.
2. A pill at the top of the screen says: `Click anywhere to start typing (Esc to cancel)...`
3. Click the place that should receive the text (a document body, not the pill — clicks pass through the pill).
4. The pill disappears, waits a quarter of a second, then types with a varied pause between characters, a longer pause between words, and a longer pause after punctuation.
5. Press Esc while it is waiting or typing to stop immediately.

## Accounts with Supabase

Friends create an account with their email and a password. Supabase stores the account. Screenshots go to a function in your Supabase project, and that function calls OpenAI with a key that stays in your project settings. Their copy of the app only contains your project URL and the public anon key.

Do this once, in order:

1. Create a project at [supabase.com](https://supabase.com).
2. Open **Project Settings → API**. Copy the **Project URL** and the **anon public** key (also called the publishable key). Leave the service role / secret key where it is. Do not put that secret in the app or in `.env`.
3. Open **Authentication → Sign In / Providers → Email**. Turn Email on, and leave **Confirm email** on.
4. Open **Authentication → Sign In / Up** and leave **Allow new users to sign up** on.
5. Open **Edge Functions → Secrets** and add `OPENAI_API_KEY` with your real OpenAI key.
6. Open **SQL Editor**, paste `supabase/migrations/20261214000000_daily_usage.sql`, and run it. This caps each account at 20 questions a day, including follow-ups. The day resets at midnight UTC.
7. Open **Edge Functions** and deploy a function named exactly `vision`. Paste `supabase/functions/vision/index.ts`. Leave **Enforce JWT** on.
8. In this folder's `.env`, set `SUPABASE_URL` and `SUPABASE_ANON_KEY`. You can clear `OPENAI_API_KEY` in copies you give to friends.
9. In the OpenAI billing dashboard, set a monthly spending cap. Every signed-in capture is charged to your OpenAI account. Anyone who can sign up can spend that credit. Turn off new signups in Supabase when you want to stop new accounts.

Restart the app. **Create account** asks for an email and a password. Open the confirmation email and click the link, then **Sign in** with that same email and password. The browser page after the link may not load; the click still confirms the account. After sign-in, they pick a username that is saved only on that computer and shown in the app. **Sign Out** is in the tray menu.

Give friends the project (or the shortcut only works on your PC) with a `.env` that has the URL and anon key, and without your OpenAI key. They install the requirements and create an account with their own email.

## Privacy

Screenshots are resized in memory (max width 1280, JPEG quality 80), base64-encoded, and sent to OpenAI. They are not written to disk. With Supabase sign-in, the image goes to your `vision` function first, then to OpenAI. The OpenAI key stays in Supabase secrets. `.env` and the saved sign-in session are gitignored.

## Troubleshooting

- **Hotkeys do nothing.** Confirm the tray icon is running (check the overflow arrow). Another tool may already own Alt+S or Alt+A. On a Mac, allow Accessibility and Screen Recording in System Settings, then quit and open the app again.
- **A Mac says the app cannot be opened.** Right-click the app, choose Open, and confirm. The Mac build is not signed with an Apple developer certificate.
- **The answer is typed into the wrong window.** Click the document after the pill appears. The short pause is there so that click can take focus.
- **Nothing is typed into an admin app.** Windows blocks simulated keystrokes from a normal process into an elevated one. Run both as a normal user, or both elevated.
- **API key errors.** For solo use, put `OPENAI_API_KEY` in `.env`. For accounts, put that key in the Supabase `vision` function secret, and put `SUPABASE_URL` plus `SUPABASE_ANON_KEY` in `.env`.
- **Sign-in says the email must be confirmed.** Open the message from Supabase and click the link, then sign in with the same email and password.
- **Region capture looks offset on mixed-DPI monitors.** The selector maps each corner through that screen's scale. A selection that crosses two monitors with different scaling can be slightly off; select on one screen when the pixels matter.
