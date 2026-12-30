<img src="https://raw.githubusercontent.com/thngkaiyuan/ha-assist-improver/main/assets/icon.png" width="128" alt="">

# Assist Improver

**Your Home Assistant's AI, easier every week.**

[![Tests on every supported Home Assistant release](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fthngkaiyuan%2Fha-assist-improver%2Fbadges%2Fstable.json)](https://github.com/thngkaiyuan/ha-assist-improver/actions/workflows/tests.yml?query=branch%3Amain)
[![Tests on Home Assistant's beta](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fthngkaiyuan%2Fha-assist-improver%2Fbadges%2Fbeta.json)](https://github.com/thngkaiyuan/ha-assist-improver/actions/workflows/tests.yml?query=branch%3Amain)
[![Tests on Home Assistant's dev build](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fthngkaiyuan%2Fha-assist-improver%2Fbadges%2Fdev.json)](https://github.com/thngkaiyuan/ha-assist-improver/actions/workflows/tests.yml?query=branch%3Amain)
[![Share of the integration's code the tests run](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fthngkaiyuan%2Fha-assist-improver%2Fbadges%2Fcoverage.json)](https://github.com/thngkaiyuan/ha-assist-improver/actions/workflows/tests.yml?query=branch%3Amain)

[![Open Assist Improver in your Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=thngkaiyuan&repository=ha-assist-improver&category=integration)

> **Early release.** Runs in my household, on Home Assistant 2026.11.0. I can't see how it does in yours, so [tell me how it's working for you](https://github.com/thngkaiyuan/ha-assist-improver/discussions/2), or [open an issue](https://github.com/thngkaiyuan/ha-assist-improver/issues).

![Saying you are cold: three turns today, one turn with exact words after the first improvement, one natural turn after the second](https://raw.githubusercontent.com/thngkaiyuan/ha-assist-improver/main/assets/smoother.png)

## How it works

Think of a self-driving car. Every time the driver takes the wheel back, that's an *intervention*, and each one teaches the car where it still falls short.

![A relaxed driver suddenly panics and grabs the wheel](https://raw.githubusercontent.com/thngkaiyuan/ha-assist-improver/main/assets/intervention.gif)

The best self-driving is one you never feel the need to supervise: **you just enjoy the ride.**

Assist Improver aims for that with your assistant. The goal is to cut the effort it takes you to get what you wanted, whether that's a change in your home or an answer to a question. It measures that effort three ways: goals that went unmet (the assistant guessed or missed what you wanted), the extra turns you spent repeating, correcting or clarifying, and changes it left behind that you didn't ask for. Every change has to leave you better off, and never worse.

1. **Learns from your own use.** Keeps your Assist conversations and their results in your Home Assistant, next to the history it already keeps. It's as private as your Home Assistant setup.
2. **Thinks.** A deep-thinking AI looks for where you had to step in and proposes changes that would have spared you the effort.
3. **Tests.** Replays the same conversations with each change, as a counterfactual experiment, on your own assistant. The replay runs in a sandboxed copy of your Home Assistant as it is today, with your devices as they were during that conversation: Home Assistant's own logic, scripts and automations run there, and only your devices are simulated, so nothing in your home moves.
4. **Asks you.** Only changes that proved they save effort reach you. You approve, ask for a revision, or decline.

Approved improvements stay even if you uninstall Assist Improver.

The principles behind each step: [Design principles](https://github.com/thngkaiyuan/ha-assist-improver/blob/main/docs/DESIGN.md).

## Where we are

Every step above works end to end, and runs every day in my household. This is the first release for other households: your conversations will show it things mine never did, and your feedback decides what comes next.

## Getting started

1. **Install:** the button at the top opens Assist Improver in Home Assistant's [Marketplace](https://www.home-assistant.io/integrations/marketplace/). Install it there, or find it by searching for **Assist Improver**.
2. **Add it:** the button below, or Settings → Devices & services → Add integration → **Assist Improver**. Keep the recommended AI model: Claude Opus 5.5 does the thinking, and a small model is added for the quick steps.

   [![Add Assist Improver](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=assist_improver)

3. **Use Assist.** When a conversation doesn't go the way you wanted, ask Assist to file an improvement. It takes the fast lane: the improver studies it as soon as the conversation ends, with no run to start.
4. **Send in past conversations:** open **Assist Improver** in the sidebar. Your conversations are listed there, and you can find one by what was said or when. Pick the ones that didn't go well, and run them. Before anything starts, it tells you what the run will do and that it costs money with your AI providers. Rather leave it all to the improver, and don't mind spending more tokens? Set a schedule in its settings, and every conversation goes to the improver.

   ![A conversation opened: what was said, the step that failed, and Send this one in](https://raw.githubusercontent.com/thngkaiyuan/ha-assist-improver/main/assets/getting-started/conversation.png)

5. **Review:** you're told when improvements are ready. Open one, check what changes, and accept it.

   ![Assist Improver: 3 improvements to review, each with what it gets you, then your conversations, each with where it stands, and Run for the new ones](https://raw.githubusercontent.com/thngkaiyuan/ha-assist-improver/main/assets/getting-started/panel.png)

   ![A review: what you get, its before and after, and why it's safe](https://raw.githubusercontent.com/thngkaiyuan/ha-assist-improver/main/assets/getting-started/review.png)

   ![What changes: a new Movie time script as a diff, and the script made visible to Assist](https://raw.githubusercontent.com/thngkaiyuan/ha-assist-improver/main/assets/getting-started/what-changes.png)

That's it. Good to know:

- **Nothing in your home changes until you accept.** Tests run in a sandboxed copy of your home. Accepted changes apply all at once, can be undone, and stay if you uninstall.
- **Every assistant benefits.** What the improver learns about your household reaches every assistant that controls Home Assistant.
- **Tested with Anthropic and OpenRouter.** Other AI providers should work too.
- **Settings** (the gear in the panel) are optimized by default: each step of the pipeline, its AI model, and what waits at it. If a model goes missing, the step says so before a run spends anything.

![The settings: your conversations flow through triage, analysis, proposals, simulation and write-up to your review, each step naming its AI model](https://raw.githubusercontent.com/thngkaiyuan/ha-assist-improver/main/assets/getting-started/settings.png)

## Actions

For bug reports (Developer tools → Actions, administrators only):

- **Recording status:** whether it's recording, how many conversations it keeps, and its last error.
- **Export recording:** one conversation as JSON, with what was said.

Developer mode (hidden, for debugging) adds List recordings, List improvements and Replay a recording.

## Your data

- **Kept in your Home Assistant:** your Assist conversations (what was said, what Assist did, and how your home was at each turn), stored next to the history Home Assistant already keeps.
- **Sent during a run:** the AI models you chose get what they need to do their work. Nothing comes to us.
- **For how long:** conversations are kept in full for at least 30 days, then condensed, keeping enough for the improver to see your household's needs as a whole. Its own logs are kept only as long as they're useful, a year at most.
- **Its own user:** an "Assist Improver" system user with no login, through which it reads your home with Home Assistant's own read-only tools. Uninstalling removes it.
- **Uninstalling** removes everything the improver stored and the AI Tasks it set up. Your accepted improvements stay.
- **You decide what's kept:** archive a conversation, or delete it for good.

## Contributing

Set-up, tests and pull requests: `CONTRIBUTING.md`, in the repository.

## License

[Apache 2.0](https://github.com/thngkaiyuan/ha-assist-improver/blob/main/LICENSE)
