# Security policy

## Supported versions

Security fixes are applied to the latest release on the `main` branch. This
project is at `0.x`; interfaces and archive formats may change between minor
versions.

## Reporting a vulnerability

Please do **not** open a public issue for a vulnerability that could expose
vault contents, archive passwords, session files, tokens, or provider
credentials. Use GitHub's private vulnerability reporting for the repository,
or contact the maintainer through the address on the GitHub profile.

Include:

- the affected version and platform;
- a minimal reproduction or proof of concept;
- the impact you believe is possible;
- whether any real vault, account, or credential was exposed.

Never include real note contents, archive passwords, session files, tokens, or
S3 credentials in a report.

## Security model and known limitations

VaultSync encrypts archive contents with AES-256 and keeps note names out of
archive names and captions. It does not hide metadata such as archive size,
upload time, device slug, repository prefix, or sync frequency. Password loss
means data loss. Native Git mode is plaintext by design and requires explicit
authorization. Local machine compromise can expose the Git repository, config,
and saved provider sessions.

See the "Security model" section of the README for details.
