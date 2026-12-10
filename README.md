# Zain Team Tasks

A task tracker for managers, their team leaders and team members, with deadline reminders.

- **Managers** sign up (**New manager**) and add their team leaders. Everyone a manager adds is a **team leader** by default (untick "Team leader" for someone who only does tasks).
- **Team leaders** add their own team members and assign tasks with a deadline and priority to themselves or their team, edit or delete them, and see their team's progress. Managers do the same with their team leaders.
- **Team members** sign in with the details their leader gave them, see only their own tasks, and mark each one done or not done. They can also **edit** their tasks (title, details, priority, deadline). The leader sees "✎ Edited by …" on the task. Only the person who assigned a task can give it to someone else or delete it, and a cascaded copy can't be moved past the original deadline.
- Each leader's team and tasks are private from other leaders. The people above a leader (their manager, and anyone above that) also see the tasks that leader gave to themselves and their team, marked **View only**: they can filter by those people and search them, but only the two people on a task can change it.
- **Cascading:** in **My team**, click **Make team leader** on anyone who isn't one yet. They can then add their own team. When you give them a task, they click **Cascade** to send a copy to some or all of their people, optionally with an earlier deadline. Your task shows "2 of 5 done" with each person's status and completes by itself when every copy is done. This works through any number of levels (you → supervisors → staff → …).
- **Gifts stock:** the **Gifts stock** tab keeps a private list of gifts and giveaways with photos and the quantity in each location (it starts with HQ Store, Yadaodeh Store, Marketing Store and Marketing Office, which you can rename or add to). To remove a location that still has stock, click **Delete** on it in **Locations & people** and choose where to move its quantities (HQ Store by default); they're added to what's there. Or choose **Delete with everything in it**: its quantities go, items stocked only there are deleted, and items also in other locations keep those quantities. In **Locations & people**, tick the team members who fill in each location; they only see the locations you give them and can add items, photos and counts, but not delete. Every quantity change is logged. Items with fewer than 50 in total are flagged **Running low** (or at their own alert level, if set); click **⚠ Running low** to see just those, or search for "low". **Share with manager** creates a read-only link (no sign-in needed) that you can replace or turn off any time. **⬇ Excel** downloads the list as a CSV. **⬆ Upload Excel** adds or updates items from an .xlsx or CSV file with columns for the item code, description and quantity: a sheet named like a location goes there and the rest go into **HQ Store** unless you pick another existing location (uploads never create locations). Before anything is saved, **Check the difference** lists the new items and every quantity that changes (was, now, difference), plus stock in those locations that the file leaves out; tick **Delete all current quantities and take the stock from this file** to start from zero, so anything the file doesn't list becomes 0 in every location, pictures in the sheet (inserted over a row or placed in a cell, JPG/PNG/WebP up to 3 MB each) become the item's photo when it has none (tick "Also replace photos" to overwrite), items are matched by their code (so a later upload updates them), and each quantity replaces that location's count.
- **Jobs:** every task has a **Job**: Branding, Advertising, Social media, Media, Production or Events to start with. The manager clicks **Edit list** next to the Job field to add, rename or delete jobs; everyone in the manager's team uses the same list. Cascaded copies keep the job, the **All jobs** filter shows one job at a time, and deleting a job leaves its tasks without one.
- **Checklists:** picking **Events** fills in a checklist (Design, Booth, Branding elements, Ice box, Ushers, Shirts, Activation, Testing, Installation, Production files) that you can change in the form before adding the task. The manager edits each job's ready-made checklist with **☑ Checklist** in **Edit list** (any job can have one); tasks already assigned keep their own. On a task, click **Checklist** to tick items (it shows who ticked each one), add or remove items; any task can get a checklist with **☑ Checklist**. Cascaded copies get their own unticked copy of the checklist.
- **Search:** find tasks by title, details, person or job (press `/` to jump to the search box). Search looks through every status, including done tasks.
- **Stay signed in:** sign-ins last about a year and renew themselves while the app is used, so nobody is signed out unless they click **Sign out** (or their password is reset).
- **Zain look:** colors come from the Zain Branding Kit 2026 (teal, navy, deep navy, magenta, yellow) and follow the device's light or dark mode.
- **Reminders:** the app shows a banner and a counter for tasks due within 24 hours or overdue. Once a user turns on reminders, it also sends a desktop notification while the app is open. Data refreshes every minute.
- **Phone notifications:** tap the 🔔 bell to turn them on for each phone or computer (on iPhone, add Team Tasks to the Home Screen first). You get one when you're **given a new task** (assigned, cascaded or reassigned to you), when the other person on a task finishes, reopens, reschedules or edits it, when a whole cascade is done, and once a day at 9:00 if anything is overdue.

## Run it

Needs only Python 3.9+, which comes with macOS. Nothing to install.

```bash
cd team-tasks
python3 server.py
```

Open http://127.0.0.1:8000, choose **New manager**, and create your account.

### Let your team use it on the same network

```bash
HOST=0.0.0.0 python3 server.py
```

Team members then open `http://<your-computer's-IP>:8000`.

## Settings (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `HOST` | `127.0.0.1` | Address to listen on (`0.0.0.0` for your network) |
| `PORT` | `8000` | Port |
| `TEAM_TASKS_DB` | `data/team_tasks.db` | SQLite database file |
| `SECURE_COOKIES` | off | Set to `1` when serving over HTTPS |
| `LEADER_SIGNUP_CODE` | none | If set, new team leaders must enter this invite code to sign up |

## Host it online on Railway

The repo includes a `Dockerfile` and `railway.json`, so Railway builds it with no extra setup.

1. **Put the code on GitHub.** Create an empty **private** repository at https://github.com/new (no README), then from this folder run:
   ```bash
   git remote add origin https://github.com/<your-username>/team-tasks.git
   git push -u origin main
   ```
2. **Create the Railway service.** At https://railway.com/new choose **Deploy from GitHub repo** and pick `team-tasks`.
3. **Add a volume (required, or your data is wiped on every deploy).** In the service, right-click the canvas (or press ⌘K), choose **Add Volume**, attach it to the service, and set the mount path to **`/data`**.
4. **Set variables.** Under the service's **Variables** tab, add:
   - `LEADER_SIGNUP_CODE` set to a secret phrase you share only with team leaders
   - `PORT` set to `8000`
5. **Get a public URL.** Under **Settings → Networking**, click **Generate Domain** (target port `8000`). Railway gives you an `https://….up.railway.app` address with HTTPS.
6. Open the URL, choose **New manager**, enter the invite code, and create your account. Share the URL with your team.

Every `git push` to `main` redeploys automatically. Your data stays on the `/data` volume.

## Forgot a password?

- **Team members:** their team leader resets it from **My team → Reset password**.
- **Team leaders:** run the reset tool where the database lives. On Railway, open the service's **Console** tab; locally, use this folder. Then run:
  ```bash
  python reset_password.py
  ```
  It asks for the email and a new password (typing is hidden), and signs that account out everywhere.
- **Team leaders, without a console:** in Railway's **Variables** tab add `RESET_ACCOUNT_EMAIL` (the account email) and `RESET_ACCOUNT_PASSWORD` (the new password), and deploy. After you sign in, **delete both variables**.

## Files

- `server.py`: HTTP server, JSON API, SQLite storage, sign-in sessions
- `static/`: the web app (`index.html`, `app.js`, `style.css`)
- `data/`: the database, created on first run locally (back this folder up)
- `Dockerfile`, `railway.json`: production build and Railway deploy settings

## Security notes

Passwords are hashed with PBKDF2-SHA256. Sessions use HttpOnly, SameSite cookies, and the API accepts only JSON requests (this blocks cross-site form posts). Before putting it on the internet, run it behind HTTPS (for example a reverse proxy or a hosting platform) with `SECURE_COOKIES=1`.
