# Meeting Buddy Co-Worker — Freefall-powered Live Meeting Bot

A live co-worker bot for Meeting Buddy. It wraps [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) (MIT) inside a Linux Docker Desktop container and adds:

- **Google Meet**: joins meetings in a containerized Chromium session
- **Live STT**: transcribes meeting audio in real time via PulseAudio capture
- **Screen sharing**: presents its desktop into the call
- **Meeting Buddy integration**: server callbacks and MCP tools for the Meeting Buddy backend

## License

MIT, see [LICENSE](LICENSE). Freefall is MIT-licensed by its authors.
