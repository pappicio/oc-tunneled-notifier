# OC Tunneled Notifier

[OpenCreator Notifier](https://github.com/pappicio/opencreator_notifier) for the **SBC** (Raspberry, Radxa, Orange Pi...)
of a Creator 5, in **tunneled and in SoC mode**: notifications of the print, of the macros and of the other plugins, with the photo of
the camera, on 15 services. In Python, standard library only: nothing runs on the printer.

> **Disclaimer**
>
> This plugin is provided "as is", without warranty of any kind, express or implied. Whoever installs or uses it does so entirely at
> their own risk and under their own full responsibility. To the maximum extent permitted by law, the author accepts no
> liability of any kind for any damage, loss or injury, direct or indirect, to the printer, to prints, to property, to data or
> to people, arising from installing it, using it or not being able to use it. By installing it you accept these terms.

| Where | Plugin |
|---|---|
| SBC | this one |
| Printer | [opencreator_notifier](https://github.com/pappicio/opencreator_notifier), in native C |

## Install

On the SBC, as your normal user (for example `pi`):

    oc-plugin install https://github.com/pappicio/oc-tunneled-notifier

It asks where **Apprise** (the program that delivers the notifications) runs:

1. **on this SBC**: installed in its own Python environment, `~/opencreator_notifier_venv`;
2. **on another machine of your network**, by IP address: nothing is installed here. If that machine has no Apprise
   server, the installer offers to install it there over SSH.

Then open `http://<SBC IP>:8888/` (also in the Mainsail menu, "OC Notifier") and log in with the user the plugin
runs as. Update with `oc-plugin update oc-tunneled-notifier` (it asks nothing), remove with
`oc-plugin remove oc-tunneled-notifier`: the settings stay in `~/printer_data/opencreator_notifier_data`.

**What the installer checks**: Mode Monitor on the SBC, API Server on the printer; what is missing is
installed, asking first. It also removes the part that the printer's notifier had put on the SBC (backup in
`~/printer_data/config/backup`). Python 3.9 or newer is needed.

**Coming from opencreator_notifier 0.9.x on the SBC?** `oc-plugin remove opencreator_notifier --keep-data`, then install this
one: the settings are the same.

**One notifier is enough.** If the printer already has [opencreator_notifier](https://github.com/pappicio/opencreator_notifier),
the installer says so and stops. Both work in tunneled and in SoC mode; if both are there anyway, in SoC mode this one keeps
quiet. [OC Spaghetti](https://github.com/pappicio/oc-spaghetti) 0.4.0 or later finds the notifier by
itself, wherever it is.

## Tunneled and SoC mode

The notifier asks the API Server of the printer for the mode, every 5 seconds, and follows the Moonraker in use: the one of
the SBC in tunneled mode, the one of the printer (port 7125) in SoC mode. The SBC has to stay on. Prints,
macros and other plugins are notified in both.

**Macros.** The custom macros are written in the page and copied to the printer too: through its Moonraker in SoC
mode, through its API Server (1.24.6 or later) in tunneled mode; with an older one, at the next switch. Restart Klipper to load them. At the
first copy, the ones that only the printer has are taken here. The page lists the macros of the Klipper in use. In SoC mode
they are reported by a Klipper module that comes with [API Server](https://github.com/pappicio/api-server) 1.24.0 or later.

## What it does

- Print started, paused, resumed, completed, cancelled, in error; printer ready; progress every N %. Each with or without photo.
- Macros: a notification when the ones you choose are run. Custom macros can be written from the page (then restart Klipper).
- Other plugins: one HTTP call, see [docs/PLUGIN_API.md](docs/PLUGIN_API.md).
- Services: Bark, Discord, Email (SMTP), Google Chat, Gotify, Home Assistant, Matrix, Mattermost, Microsoft Teams, ntfy, Prowl,
  Pushover, Pushsafer, Slack, Telegram.
- Page in English, French and Italian; other languages can be added, see [Languages](#languages).

The camera is the one of the printer: `http://<printer IP>:8080/?action=snapshot`, it can be changed in the page.

## Languages

A language is one file, `web/languages/<code>.json`, and the page lists all the ones it finds. To add one:

1. Download English from the page, translate the texts, set `code` (`de`, `pt-BR`), `name` and `native_name`. What is between `{ }` stays as it is.
2. Upload it from the page (it is kept in the data folder, updates do not touch it), or put it in `web/languages/` to have it in the plugin.

Texts that are missing are shown in English.

## On the touchscreen

With [HappyScreen](https://opencreatorcfw.github.io/happyscreen/) 0.8.0 or newer the printer's touchscreen can have a **Notifier**
page. Turn on **Add to HappyScreen** in the web page and tick what you want there; it is saved at once. It is off until you want it.
On the screen: **Settings**, **HappyPlugins**, or hold a widget on the home screen and add **Notifier**.

- It can switch all the notifications on and off, or only one service, one event or the other plugins; send a test and a picture of
  now, and it says if a service refused it.
- **There is no login on the touchscreen**: who can touch it, or use the Moonraker of the printer, can use what you ticked. It shows
  only the names of the services, never addresses or tokens.
- The choice is kept on the printer, so it is the same for this plugin and for opencreator_notifier.
- The page talks with this plugin through Moonraker, never through Klipper, and only while it is open. The API Server of the printer
  (1.25.0 or newer) puts it there and takes it away.

## Apprise on another machine

To change the choice, in the plugin folder: `sh scripts/apprise_setup.sh`, then `oc-plugin restart oc-tunneled-notifier`. The
address alone can also be changed in the page. To install the server by hand, on that machine (Linux with systemd):

    curl -fsSL https://raw.githubusercontent.com/pappicio/opencreator_notifier/main/server/install.sh | sh

or the official one: `docker run -d --name apprise --restart unless-stopped -p 8000:8000 caronc/apprise`

Only `http://` on your own network: the addresses and tokens of your services travel to that machine. Do not open it to
the internet.

## Files

| | |
|---|---|
| `app/notifier.py` | the service: page, API, Moonraker monitor |
| `app/screen.py`, `app/happypage.py`, `app/happyscreen.py` | the page on the touchscreen of the printer |
| `app/printer.py` | SoC or tunneled mode: which Moonraker to follow |
| `app/macro_sync.py` | custom macros copied to the printer |
| `app/plugin_events.py` | notifications of the other plugins |
| `app/apprise_sender.py`, `app/oc_sender.py` | delivery, through Apprise here or on another machine |
| `klippy/oc_notifier.py` | Klipper module: tells the service which macros are run |
| `/tmp/opencreator-notifier.log` | log |

Tests: `python3 tests/run.py`
