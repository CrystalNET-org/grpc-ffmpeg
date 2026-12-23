# Security

## Reporting a vulnerability

Please report security problems privately through
[GitHub's vulnerability reporting](https://github.com/CrystalNET-org/grpc-ffmpeg/security/advisories/new),
not as a public issue. Include what is affected, how to reproduce it, and the versions of the
worker image and the client.

You will get an answer as soon as possible. Fixes are released as a new version and
announced in a security advisory.

## Supported versions

Only the latest release receives security fixes.

## Security model

A worker runs `ffmpeg`, `ffprobe`, `mediainfo` and `vainfo` with any arguments a client sends.
That makes a client that may call a worker as powerful as a user logged in on it:

- ffmpeg reads and writes any file the worker can access, and opens network connections.
- ffmpeg can be brought to load and run code, for example a library it was first told to
  write. The worker refuses the ways of doing so that are known (a hardware device driver
  given as a path), but ffmpeg has too many options for a list of refused ones to be complete.

The four binaries are therefore a description of what a worker is for, not a boundary: **who
may call a worker may run code as its user.** The worker relies on:

- the token (`VALID_TOKEN`), which every call must carry and without which the worker does
  not start (unless `ALLOW_UNAUTHENTICATED` is set),
- TLS (`USE_SSL`) or a network nobody else has access to, as the token is sent with every
  call,
- running as an unprivileged user in a container that can write only the directories it
  needs, which is what limits someone who has the token.

Vulnerabilities are problems within this model, such as:

- a call accepted without a valid token,
- anything an unauthenticated network peer can do to a worker beyond being refused,
- a client made to run or send something it should not, by a worker, by someone on the
  network, or by another user of the machine it runs on,
- a holder of the token getting beyond the worker's user and container.

That a holder of the token can read, write and execute as the worker's user is expected
behaviour.
