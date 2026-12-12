# Stage 27 — independent recovery

Scope: Bir History, its archived raw listings, and the proposed four-database split. No migration, deletion, key rotation, deployment, paid-plan change, or change to the running backup schedule was performed.

## Verified permanent recovery set

Release: https://github.com/antonina-katlinskaya/kufar-radar/releases/tag/bir-recovery-stage27-2026-12-12

Manifest SHA-256: `2966a4113ba900e561bbdc7249cc2f47b7deaa4ecfc3f23ad9411f812f2753c5`.

The 31 encrypted assets contain seven former full SQL dumps, all 18 permanent payload packets, a reconstructed exact archive (3,500 rows), four isolated database files (590,309 original rows), and split routing/view definitions. The latest source backup run is 48910740964, dated 2026-12-12 01:08 UTC. All legacy ciphertext digests, SQL integrity, complete table fingerprints, archive payload hashes, references and sequences were verified. Archive metadata was read using bounded SELECT queries; no D1 database writes were made. Previous releases are preserved.

## Recovery keys

The private RSA-3072 keys were generated independently on the two Windows devices. On each, the private key is in `%LOCALAPPDATA%\KufarRadarRecovery\stage27-rsa3072.dpapi`, encrypted with Windows DPAPI for that Windows user. The two public keys in recipients.json can encrypt future backups; they cannot decrypt existing files. Neither Cloudflare API token nor GitHub token is part of new KRB2 encryption. RSA-OAEP SHA-256 wraps the random per-file Fernet key; Fernet authenticates the ciphertext, including a hash of the metadata header. Do not copy private keys into GitHub, email, logs or chat.

Windows DPAPI is tied to the Windows profile. Loss of both devices/profiles can still make the recovery set inaccessible; arrange a separate password-protected portable private-key escrow before reinstalling either device. No portable private-key export has been made without a user-chosen offline storage destination and passphrase.

## Recovery checks

On the Python-equipped device, from the locally saved tools directory:
```powershell
Set-Location "$env:LOCALAPPDATA\KufarRadarRecovery\tools-stage27"
python -m rehearsal.stage27.recover_windows --manifest-sha 2966a4113ba900e561bbdc7249cc2f47b7deaa4ecfc3f23ad9411f812f2753c5 --offline
```

The cache is `%LOCALAPPDATA%\KufarRadarRecovery\checkpoint-2026-12-12`. The offline verification restores SQLite only in a temporary directory, validates the manifest and fingerprints, then removes the temporary plaintext. The native Windows verifier checks authenticated decryption of all files without Python; it does not execute SQLite SQL. No Cloudflare connection is used by either verifier. No Windows execution-policy change is required or authorized.

GitHub tests: https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/48957092169 and https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/48958207956.

## Next stages

The existing daily production backup workflow still uses the former encryption scheme. Do not change or revoke its API token until all necessary newer legacy backup assets are converted (or retained with the old decryption secret in a secure recovery process). The independent encryption engine and the reusable future checkpoint packer are implemented and tested in this rehearsal branch. The future packer must receive a consistent captured set of all four split roles and any referenced archive databases. It refuses missing roles, unresolved archive payloads, uncheckpointed journals, changed input files, and corrupt restore sets; queue and applied-version rows are retained. The capture fence, actual D1 import, operational cutover/rollback, and deployment of recurring independent backup logic are for stages 28–29. Existing operational Kufar Radar and Coddi databases are not part of this Bir History snapshot.
