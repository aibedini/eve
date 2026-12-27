<div align="center">

# ⚡ EVE

### One panel for all your 3x-ui servers

Clients, renewals, resellers, money, messages and server health in one place.

**English** · [فارسی](README_FA.md)

[![Tests](https://github.com/aibedini/eve/actions/workflows/tests.yml/badge.svg)](https://github.com/aibedini/eve/actions/workflows/tests.yml)
[![Security](https://github.com/aibedini/eve/actions/workflows/security.yml/badge.svg)](https://github.com/aibedini/eve/actions/workflows/security.yml)
[![Docker](https://github.com/aibedini/eve/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/aibedini/eve/actions/workflows/docker-publish.yml)

[![Release](https://img.shields.io/github/v/release/aibedini/eve?style=flat-square&color=6f42c1)](https://github.com/aibedini/eve/releases)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![3x-ui](https://img.shields.io/badge/3x--ui-3.7%20to%203.13-success?style=flat-square)
![Languages](https://img.shields.io/badge/UI-Persian%20%7C%20English-blueviolet?style=flat-square)

[Install](#-install) · [Screenshots](#-screenshots) · [Features](#-features) · [3x-ui versions](#-supported-3x-ui-versions) · [Configuration](#️-configuration) · [Docs](#-documentation)

![EVE dashboard](docs/images/en/dashboard.png)

</div>

## 👋 What is EVE?

One 3x-ui panel is easy to run. Five panels, a few thousand clients and a group of resellers are not.

EVE connects to your existing [3x-ui](https://github.com/MHSanaei/3x-ui) panels and gives you one dashboard for all of them. You create and renew clients there, resellers work from their own wallet, customers get a clean subscription page, and you hear about a filtered server before your users tell you.

EVE does not replace 3x-ui. Your panels keep running as they are, and EVE talks to them through their API.

## 🚀 Install

### 🐧 Ubuntu

Run this as **root**:

```bash
bash <(curl -Ls https://raw.githubusercontent.com/aibedini/eve/main/setup.sh)
```

Choose `1` in the menu. The installer asks for your domain, an admin username and password, and the database (PostgreSQL is recommended, SQLite also works). When it finishes, it prints the panel address.

After that, type `eve` on the server any time to open the management menu:

| Need | Menu option |
| --- | --- |
| ⬆️ Update from GitHub, or from a ZIP file | `2` or `3` |
| 🔒 SSL with Let's Encrypt, or self-signed | `4` or `5` |
| 🐘 Move from SQLite to PostgreSQL | `6` |
| 🚚 Move everything from another server over SSH | `7` |
| 🩺 Check services, read logs, restart | `h` |

### 🐳 Docker

```bash
git clone https://github.com/aibedini/eve.git
cd eve
cp .env.docker.example .env
nano .env        # set DOMAIN, POSTGRES_PASSWORD and INITIAL_ADMIN_PASSWORD
docker compose pull
docker compose up -d
```

The first start uses plain HTTP. For a trusted certificate set `SSL_MODE=letsencrypt` in `.env`. Details are in [DOCKER.md](DOCKER.md).

> [!NOTE]
> The Compose file does not start the Telegram bot worker yet. If you need the customer bot, use the Ubuntu installer.

### 📴 Server without internet access

Build a bundle on a machine that has internet, copy it over and install from it: [offline guide](OFFLINE_INSTALL.md).

### ✅ First steps

1. Log in and open **Servers → Add Server**. Enter the panel address with a username and password, or an API token on 3x-ui v3.
2. Open the dashboard. Your inbounds and clients appear after the first sync.
3. Set the panel language and calendar in **Settings**.
4. Create packages, then add resellers in **Users** if you have any.

## 📸 Screenshots

These are real EVE pages filled with made-up data.

**🖥️ Servers:** live speed, CPU and RAM, panel version, and a clear mark on a server that is filtered in Iran.

![Servers page](docs/images/en/servers.png)

**📱 Subscription page:** what your customer sees. On the left the server is filtered, so the page says so by itself.

<p align="center"><img src="docs/images/en/subscription.png" width="620" alt="Customer subscription page"></p>

<details>
<summary><b>More screenshots</b> (renewals, finance, page templates)</summary>

<br>

**⏰ Renewal monitor**

![Renewal monitor](docs/images/en/monitor.png)

**💰 Finance**

![Finance page](docs/images/en/finance.png)

**🎨 Subscription page templates**

![Page template editor](docs/images/en/page-template.png)

</details>

## ✨ Features

### 👤 Clients

- Create, edit, renew, enable, disable, reset traffic, rotate credentials and delete, on any server
- One row per client, even when the client is in several inbounds or on a shared 3x-ui node
- Renewals show each step live: connecting, applying, verifying. EVE reads the result back from the panel before it reports success
- Cancel a pending purchase or renewal, or reverse a finished one, with a refund to the wallet it was paid from
- An Activity list that shows what is running, what is done and what failed

### 🚨 Servers and filtering

- Tests every server from Iran and from abroad, and tells apart "filtered in Iran", "Iran access" (no international connection) and "no response"
- Sends a Telegram alert when the state changes and again when the server recovers
- Shows the state on the dashboard and in the customer's subscription page, with no manual announcement
- Restarts X-UI once a day in the quietest half hour, for the servers you choose (the panel must be on HTTPS)
- **Pulse** tests real configs for latency, packet loss and speed, from the EVE server or from a remote agent
- **Links (BNQO)** watches the network path between your servers with a small agent on each side

> [!NOTE]
> Filtering checks are off by default. When you turn them on in the Servers page, EVE sends the IP and port of your enabled servers to check-host.net and Globalping. These tests cannot detect a block that exists only on Hamrah-e Aval (MCI) mobile internet. For that case you can set the message by hand for each server.

### 📱 Subscription page

- Usage, remaining days, server status, QR code, app guides and FAQ, in Persian or English
- Five templates, with sections you reorder by dragging and a live preview
- Each config shows its inbound name, so customers know which one to use
- Editable manual setup guide, with your own text, tutorials and download links
- Announcements for selected servers, backup configs, and online chat
- Custom subscriptions, to put any set of configs behind one link

### 💼 Resellers and money

- A wallet for each reseller, plus server and inbound access limits
- Global or personal packages, prices per GB and per day, and volume tariffs
- Bank cards, deposit receipts with approval, and transactions
- Monthly income, cost and profit by day and by bank card
- Reseller statements with Excel export
- A support team with its own roles, limits, commission and payroll

### 🤖 Telegram bot

- Customers buy, renew, check their services, charge their wallet and contact support
- Free trial, emergency access, invite links, promo codes and required channel membership
- Each reseller can have their own bot
- Scheduled X-UI panel backups to Telegram
- The bot can go out through a proxy or Xray when Telegram is blocked on the server

### 📨 SMS and WhatsApp

- Reminders before expiry, on low volume, and after the service ends
- SMS Center shows who will get a message, who was skipped and why, and whether the message was delivered
- Quiet hours, daily limits and opt-out, and a reminder is dropped when the customer renews first
- Follow-up for idle accounts and for customers who did not renew

> [!NOTE]
> SMS is sent through a GMweb gateway, and WhatsApp needs a compatible gateway. Neither is included in EVE.

### 🔐 Security and maintenance

- Two-factor login with an authenticator app or a security key
- Separate permissions for each role, and an audit log that shows tampering
- Panel passwords and tokens are stored encrypted
- Scheduled database backups, and a full backup for moving to a new server
- **EVE Doctor** checks panels, workers, queues, Redis and the database
- Update from the dashboard or from the `eve` menu

### 🌍 Made for Persian too

The main pages, the bot and the subscription page work in Persian and English, right to left, with Jalali dates and Tehran time. A few less-used pages are still English only.

## 🧩 Supported 3x-ui versions

| 3x-ui | Status | Notes |
| --- | :---: | --- |
| `3.7` to `3.13` | ✅ Certified | Checked against the source of each version |
| `3.3.1` to `3.6` | 🟢 Supported | Baseline v3 behavior |
| `3.0` to `3.3.0` and `2.x` | 🟡 Limited | Client management works, but EVE cannot read some panel settings or restart the panel |
| `3.14` and newer | ⚪ Not checked yet | EVE uses the safe baseline and shows a warning |

EVE detects the version from the panel itself. The full list of endpoints it uses is in the [endpoint registry](docs/XUI_ENDPOINT_REGISTRY.md).

## ⚙️ Configuration

The installer and the Docker image create the secrets for you. You need this table only for a manual setup.

| Variable | What it does |
| --- | --- |
| `DATABASE_URL` | PostgreSQL address. Without it EVE uses SQLite |
| `REDIS_URL` | Redis address, shared by the web and background processes |
| `SESSION_SECRET` | Signs login sessions. Required in production |
| `SERVER_PASSWORD_KEY` | Fernet key that encrypts panel passwords. Required in production |
| `EVE_BACKUP_KEY` | Key that encrypts backup files |
| `INITIAL_ADMIN_USERNAME`, `INITIAL_ADMIN_PASSWORD` | First admin account |

> [!WARNING]
> Keep a copy of `SERVER_PASSWORD_KEY` and `EVE_BACKUP_KEY` somewhere safe. Without them you cannot read saved panel passwords or open encrypted backups.

## 🏗️ How it works

```mermaid
flowchart LR
    A["🌐 Admins and resellers"] --> WEB["EVE web"]
    B["📱 Subscription page"] --> WEB
    C["🤖 Telegram bot"] --> DB
    WEB --> DB[("PostgreSQL")]
    WEB <--> R[("Redis")]
    BG["⚙️ Background worker"] <--> R
    BG --> DB
    WEB --> X["🖥️ 3x-ui panels"]
    BG --> X
    C --> X
    BG --> M["📨 SMS, WhatsApp, Telegram"]
```

The web process answers requests. The background worker reads the panels, sends messages and runs scheduled jobs, so a slow panel does not block the dashboard.

## 🧑‍💻 Development

You need Python 3.11 or newer. SQLite is enough for local work.

```bash
git clone https://github.com/aibedini/eve.git
cd eve
python3 -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements.lock

export FLASK_ENV=development
export INITIAL_ADMIN_PASSWORD='choose-a-password'
export EVE_SKIP_IMPORT_MIGRATIONS=1

python -m panel.migrate
python app.py
```

Open `http://127.0.0.1:5000` and log in as `admin`.

The code lives in `panel/` (models, services, routes, jobs), and `app.py` ties it together. Before you send a pull request, run the tests for the files you changed:

```bash
pip install pytest
python scripts/affected_tests.py --tier 1 --changed panel/routes/clients.py
```

## 📚 Documentation

| Topic | Link |
| --- | --- |
| 📘 All documents | [docs/README.md](docs/README.md) |
| 🛠️ Daily operations | [OPERATIONS_RUNBOOK.md](docs/OPERATIONS_RUNBOOK.md) |
| 🏷️ Packages and pricing | [PRICING_GUIDE.md](docs/PRICING_GUIDE.md) |
| 🎧 Support team | [SUPPORT_GUIDE.md](docs/SUPPORT_GUIDE.md) |
| 🌐 BNQO network monitoring | [docs/bnqo](docs/bnqo/README.md) |
| 🔐 Security | [docs/security/ARCHITECTURE.md](docs/security/ARCHITECTURE.md) |
| 📝 What changed | [CHANGELOG.md](CHANGELOG.md) |

## 🤝 Help and contributing

Found a bug or have an idea? Open an [issue](https://github.com/aibedini/eve/issues). Please remove passwords, tokens, phone numbers and subscription links from logs and screenshots first.

Report security problems privately, as described in [SECURITY.md](SECURITY.md).

<div align="center">
<br>

If EVE makes your work easier, give it a ⭐

</div>
