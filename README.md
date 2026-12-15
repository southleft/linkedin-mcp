# LinkedIn MCP

**Who’s still waiting on me?** Give your AI assistant a few LinkedIn messages and comments. It can sort an estimate request ahead of a sales pitch, flag a question you missed and help draft a reply.

Start with text you paste. For live access, [ask your agent to check what’s possible](docs/connected.md) before installing anything. Signing in to Chrome alone won’t connect your inbox.

[Set up with your agent](#set-up-with-your-agent) · [Try the demo](#try-it-without-an-account) · [Connect LinkedIn](docs/connected.md) · [Tool reference](CAPABILITIES.md)

**60-second trailer** · [Read the transcript](docs/trailer.md)

https://github.com/user-attachments/assets/6a925dd7-9826-4ee4-a31d-e93438e51370

## Set up with your agent

Paste this into **Codex** or **Claude Code** on your computer. Your agent needs permission to run local commands.

```text
Set up https://github.com/tpitre/linkedin-mcp for this client in review-only mode.
Follow docs/setup.md in the repo. Keep my existing MCP settings.
Run the sample inbox and show me who needs a reply and why.
Don't sign in to LinkedIn, open my inbox or send anything.
```

Your agent handles the dependencies and tests the server before adding `linkedin-review` to your client. Restart the client, open a new chat and try this example.

> Use linkedin-review to prioritize these incoming messages. Draft a short reply to the highest priority one. Keep it here in chat.
>
> One-to-one DM from Avery — Can you share an estimate for a design system audit?
>
> Comment from Sam — How do you measure whether teams use the components?

**Review-only works on text you provide.** It has no account access, background monitoring or send tools. Your AI client still sees what you paste. Remove names and private details before trying your own messages.

## Try it without an account

The [sample inbox](examples/inbox.json) has three items. Here’s the order to tackle them in.

| Priority | What came in | Next step |
| --- | --- | --- |
| High | Avery wants an estimate | Ask about scope or timing |
| Normal | Sam asks about component adoption | Draft a public reply |
| Low | Riley offers a software demo | Check whether it’s relevant |

To run the same sorting rules yourself, use Python 3.12+ in a [downloaded copy](https://github.com/tpitre/linkedin-mcp/archive/refs/heads/master.zip) of the repo. No packages or credentials required.

```sh
python3 scripts/setup.py
```

Prefer the terminal or use Claude Desktop? [Manual setup and troubleshooting](docs/setup.md#manual-setup).

## What needs a LinkedIn connection?

- **Pasted DMs and comments** work immediately after review-only setup.
- **Official comment reads, publishing and analytics** need [permissions on a LinkedIn developer app](docs/connected.md#choose-what-to-connect). An approved publishing app may still lack permission to read comments.
- **Live personal DMs** require a [separate unofficial session](docs/connected.md#personal-messages) that can put an account at risk.

[Full server guide](docs/connected.md) · [Development](docs/connected.md#privacy-and-development) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)
