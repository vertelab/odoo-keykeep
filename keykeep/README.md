# Keykeep — Credential Management

Keykeep lagrar tjänstecredentials (API-nycklar, tokens, lösenord) krypterat med
per-credential Fernet-nycklar, wrappade av en master-nyckel från Odoo-konfigurationen.

## Installation & master-nyckel (keykeep_encryption_key)

Master-nyckeln läses från **odoo.conf** (env/config), ALDRIG från databasen:

```ini
[options]
keykeep_encryption_key = <Fernet key>
```

Generera en nyckel:

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Utan `keykeep_encryption_key` i odoo.conf blockerar modulen alla credential-operationer
med ett tydligt fel — det finns ingen auto-generering i DB längre.

### Salt-pillar

Eftersom odoo.conf är Salt-managed på ledningssystemet ska nyckeln levereras via
pillar (t.ex. `odoo:config:keykeep_encryption_key`) till odoo.conf. Se
`odoo/*.sls`-staten på Salt-mastern. Nyckeln får INTE hamna i en repo eller i
ir.config_parameter.

## Migration (18.0.1.1.0 → 18.0.1.2.0) — hardening

Moduluppgraderingen kör `migrations/18.0.1.2.0/pre-migrate.py` som:

1. Verifierar att `keykeep_encryption_key` finns i odoo.conf (avbryter annars med instruktion)
2. För varje credential utan `secret_key`: skapar per-credential nyckel (wrappad av master)
3. Migrerar legacy-värden från `ir.config_parameter` (`keykeep.encryption_key`,
   `keykeep_credential_<id>_password`, `keykeep_credential_<id>_key_value`) till
   kolumnerna `password_cipher`/`key_value_cipher`
4. Omskrypterar versions-snapshots till respektive credential-nyckel
5. Raderar legacy config-params efter framgång

Skriptet är **idempotent** — körs bara för credentials som saknar `secret_key`.

### BREAKING: read-vägen

- `read()` på `keykeep.credential` returnerar **chiffertext**, aldrig plaintext
- Plaintext fås bara via explicita, audit-loggade actions:
  - `action_reveal_password` / `action_copy_credential` (UI, `reveal`/`copy` i access-log)
  - `_read_encrypted(field, system=True)` — systemväg för integrationer (loggar `system_read`)
- Alla integrationer (t.ex. bifrost_keykeep) MÅSTE använda systemvägen

## Retention

- Access-loggar: `keykeep.access_log_retention_days` (default 730), daglig cron
  "Keykeep: Cleanup Old Access Logs"
- Versions-snapshots: `keykeep.credential_version_retention` (default 10), daglig cron
  "Keykeep: Purge Old Credential Versions" — purgen loggas per credential

## Behörighetsmodell (18.0.1.57.0) — rollseparation

Fem grupper i kategorin **Keykeep**. Ingen av dem implicerar en annan moduls
behörigheter — utom `group_accounting`, som är den enda vägen till bokföring.

| Grupp | Ärver | Kan | Ger bokföring? |
|---|---|---|---|
| **Keykeep User** | Intern användare | Läsa prenumerationer, credentials (utan reveal) | nej |
| **Keykeep Manager** | User | Hantera prenumerationer, kategorier, betalningssätt | **nej** |
| **Keykeep DevOps** | User | Full credential-hantering + reveal | nej |
| **Keykeep Accounting** | User + Bokföring/Fakturering | Skapa verifikation och leverantörsfaktura från abonnemang | **ja** |
| **Keykeep Admin** | Manager + DevOps | Allt ovan utom bokföring | nej |

**Regeln:** behörighet tilldelas, den ärvs inte tvärs modulgrupper.
`base.group_system` (Inställningar) ger **ingen** keykeep-åtkomst — en
administratör ser inte Keykeep-menyn förrän hen fått en keykeep-grupp.

Den som både administrerar hemligheter och bokför abonnemangskostnader tar
**Admin + Accounting**.

### Vad som ändrades i 18.0.1.57.0

Före denna version implicerade `group_manager` `account.group_account_invoice`,
och `base.group_system` implicerade `group_admin`. Kedjan gav varje
Inställningar-användare full faktureringsrätt utan att någon valt det.

Både kopplingarna och de direkta medlemskap de lämnat i
`res_groups_users_rel` städas av `migrations/18.0.1.57.0/pre-migrate.py`.
Migrationen rör **bara** användare där keykeep var bärare — den som har
faktureringsrätt via Odoos egna Basic/Bookkeeper/Accountant påverkas inte.

⚠️ Säkerhetsgrupperna ligger i `<data noupdate="1">`. XML-ändringen gäller
därför bara nya databaser; befintliga kräver migrationen.
=======
## Cron-resultat (cron_tick-kontraktet)

Alla keykeep-cron-tasks körs av `cron_tick` och returnerar kontraktets form
`{'result': {...}, 'metrics': {...}, 'objects': [...]}`. `count` är alltid
antalet poster körningen faktiskt rörde — en körning som gjorde noll arbete
rapporterar `count = 0`, aldrig `None`.

| Task | `count` | Objekt-rader |
|---|---|---|
| `_cron_update_renewal_dates` | Antal abonnemang vars förnyelsedatum flyttades fram | `keykeep.subscription`, `role='updated'`, `detail` = `gammalt → nytt` |
| `_cron_send_renewal_notifications` | Antal skickade påminnelser | `keykeep.subscription`, `role='read'`, `detail` = mottagare |
| `_cron_check_credential_expiry` | Antal skickade utgångsvarningar | `keykeep.credential`, `role='read'`, `detail` = dagar kvar |
| `_cron_check_credential_rotation` | Antal skickade rotationsvarningar | `keykeep.credential`, `role='read'`, `detail` = dagar sedan rotation |
| `_cron_cleanup_access_logs` | Antal raderade loggrader | Inga — posterna är borta |
| `_cron_purge_credential_versions` | Antal purgade versioner | Inga — posterna är borta |

Påminnelser och varningar är `role='read'`: de postar i chatter och ändrar
inget på posten. Städningen skapar inga objekt-rader — en rad som pekar på en
raderad post är en död länk. Är städningen avstängd (`retention <= 0`)
rapporteras `count = 0` med en sammanfattning som säger det.

## Record rules

- Manager/devops: ser bara credentials inom eget företag (subscription.company_id)
- Admin: global åtkomst
- Versioner + access-log följer credentialns scope via stored `company_id`
- Accounting har **ingen** credential-ACL — bokföringsrollen ser inga hemligheter

## Reveal-flöde (18.0.1.51.0) — fullskärm + chatter

`action_reveal_password` öppnar nu credential-formuläret med den dedikerade
reveal-vyn (`view_keykeep_credential_reveal_form`) i stället för den gamla
transient-wizardn. Design:

- **Fullskärm**: `target="new"`-dialoger (ActionDialog) har fått expand-ikonen
  (`fa-expand`, samma som calendar.event) via `keykeep.ActionDialog.header` +
  `ActionDialog.onExpand` i `keykeep.js`. Klick → record öppnas som
  huvudområdes-form (behåller reveal-vyn via context `keykeep_reveal_view_id`).
- **Chatter**: `keykeep.credential` ärver `mail.thread`. `_log_access` speglar
  reveal/copy/rotate/system_read/purge-händelser till credential-chattern
  (varaktig användarlogg). Odoo döljer chatter i dialoger — den syns när
  formuläret är expanderat till fullskärm.
- **Plaintext-fält**: `reveal_email`/`reveal_password`/`reveal_key` är
  icke-lagrade computed-fält som bara dekrypterar när context-flaggan
  `keykeep_reveal` är satt OCH användaren har devops/admin. Kräver
  `@api.depends_context("keykeep_reveal", "uid")` — utan den poolar en
  context-lös read cachen och reveal-vyn visar tomma värden.
- **Kopiering**: server-baserade knappar (`action_copy_email`/`_password`/`_key`)
  loggar kopieringen i access-log + chatter och returnerar värdet till
  client-action `keykeep_copy_value` (JS kopierar + notifierar). OBS: Odoo 18
  stödjer INTE `args` på `type="object"`-knappar — tre explicita metoder.

## Cron-resultat (cron-task-result-keykeep)

De sex schemalagda jobben returnerar `cron_tick`-kontraktet
`{'result': {...}, 'metrics': {...}, 'objects': [...]}`. Se `cron_tick`-
modulens README för formen.

| Task | `count` | Objekt-rader |
|---|---|---|
| `_cron_update_renewal_dates` | abonnemang vars datum flyttades fram | `keykeep.subscription`, `role='updated'`, `detail` = `gammalt → nytt` |
| `_cron_send_renewal_notifications` | skickade påminnelser | `keykeep.subscription`, `role='read'`, `detail` = mottagare |
| `_cron_check_credential_expiry` | skickade utgångsvarningar | `keykeep.credential`, `role='read'`, `detail` = dagar kvar |
| `_cron_check_credential_rotation` | skickade rotationsvarningar | `keykeep.credential`, `role='read'`, `detail` = dagar sedan rotation |
| `_cron_cleanup_access_logs` | raderade loggrader | inga — posterna är borta |
| `_cron_purge_credential_versions` | purgade versioner | inga — posterna är borta |

Påminnelser och varningar är `role='read'`: de postar i chatter och ändrar
inget på posten. `updated` hade påstått en fältändring som inte skedde.

Städningen skapar inga objekt-rader — en rad som pekar på en raderad post är
en död länk. Är den avstängd (`retention <= 0`) rapporteras `count = 0` med
en sammanfattning som säger det, inte `None`: 0 säger "körningen genomfördes
och städade inget", `None` säger "tasken rapporterade inte".

### Rättad bugg

`cred.get_credential_type_display()` finns inte — `credential_type` är en
`Selection` på en vanlig modell, så Odoo genererar aldrig metoden. Båda
varningstaskarna kastade `AttributeError` på första matchande credential,
alltså var de döda. Ersatt med uppslag i
`_fields['credential_type'].selection`.
