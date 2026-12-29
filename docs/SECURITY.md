# Security and data handling

The portfolio repository uses a default-deny tracked-file allowlist. Source, sanitized configuration, documentation, and synthetic tests are reviewed explicitly. Runtime databases, native and aggregated vendor exports, logs, rollback archives, private workflow documents, virtual environments, credential files, and environment files belong outside the publication tree.

The dashboard binds to loopback. Scan mutations require a local dashboard request token. The optional live adapter uses a fixed read-only price-history URL with redirects disabled and operator-supplied access credentials. The standalone demo defaults to CSV and generates fictional candles locally. Network responses and credentials are outside the demo and regression fixtures.

The MIT notice in [WYCKOFF-LICENSE](WYCKOFF-LICENSE) accompanies the reused Wyckoff chart-labeler data model. Review licensing for the remainder of the project before public release.
