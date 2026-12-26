> [!IMPORTANT]
> **This is a fork, kept by [Message Crate](https://github.com/messagecrate/message-crate).**
> The original is [KnugiHK/WhatsApp-Chat-Exporter](https://github.com/KnugiHK/WhatsApp-Chat-Exporter). If you want to export your WhatsApp chats, use the original: it is the maintained project, and it is what `pip install whatsapp-chat-exporter` installs.
>
> **Why the fork exists.** Message Crate imports WhatsApp history from the JSON this tool writes (`--no-html -j`). Message Crate needs to know who sent each message, and the JSON does not say enough:
>
> - A group message's `sender` is a contact's name or the digits of an id, never both, and the sender's WhatsApp id is not kept.
> - An internal `@lid` id is written as bare digits, which read like a phone number.
> - A group chat has no list of its members. (The fork now writes one: `members`.)
>
> **What the fork changes.** It adds fields to the JSON. The HTML output and the command line stay as they are upstream.
>
> **The rules of the fork.**
>
> 1. Each change is also sent to the original as a pull request. The fork is the original plus those pull requests, and it shrinks each time one is merged.
> 2. `main` starts from the original's release 0.14.0 and follows it. Where the original fixes what the fork fixed, the original's fix replaces the fork's.
> 3. Message Crate downloads a release of this fork, pinned by checksum. When the original has everything Message Crate needs, Message Crate goes back to the original and this fork is archived.
>
> So far the fork adds `sender_jid` (the phone id behind an `@lid` id), `sender_lid`, `sender_contact_name` (the sender's name in the owner's address book) and `sender_push_name` (the name the sender gave their own WhatsApp profile) to each message in the JSON, `members` to each group chat (one entry per member, with `jid`, `lid`, `contact_name`, `push_name`, `active` and `admin`). Each message also gains `reaction_details`, one entry per reaction with its `emoji`, `from_me`, the reactor's `jid` and `lid` (as `sender_jid` and `sender_lid`) and `timestamp`, on iPhone as well as Android; `reactions` stays as it is. On iPhone a reaction to an album, several photos or videos sent together, is on the album's first photo or video: the backup stores it on a row for the album that is not exported. A reply that quotes an album has the id of that first photo or video in `reply`, for the same reason. A group action, such as a member joining or leaving or the group being renamed, gains `group_action`, its text, and `group_action_jid`, the id of the member the text names. On iPhone a group being added to a community is such an action too, and a JSON action that carries no new group name, which the original words as a rename to "None", is written as the original's internal message. A media message gains `file_size`, the size in bytes that WhatsApp recorded for the file, which is there when the file is missing from the backup; it is `null` where the backup records none. The licence is MIT, as in the original; see [LICENSE](LICENSE).
>
> Release 0.14.0 of the original took over four things the fork once carried: crypt14 decryption at the known offsets, iOS quoted replies whose parent id is not 20 bytes, nested media folders in an iPhone backup, and the whole message id. On iPhone `key_id` is now the whole id and `reply` the whole id of the quoted message, so the fork's `full_key_id` and `reply_key_id` are gone.

# Whatsapp-Chat-Exporter
[![Latest in PyPI](https://img.shields.io/pypi/v/whatsapp-chat-exporter?label=Latest%20in%20PyPI)](https://pypi.org/project/whatsapp-chat-exporter/)
[![License MIT](https://img.shields.io/pypi/l/whatsapp-chat-exporter?color=427B93)](https://github.com/KnugiHK/WhatsApp-Chat-Exporter/blob/main/LICENSE)
[![Python](https://img.shields.io/pypi/pyversions/Whatsapp-Chat-Exporter)](https://pypi.org/project/Whatsapp-Chat-Exporter/)
[![Matrix Chat Room](https://img.shields.io/matrix/wtsexporter:matrix.org.svg?label=Matrix%20Chat%20Room)](https://matrix.to/#/#wtsexporter:matrix.org)
[![Since 2021](https://img.shields.io/github/created-at/knugihk/WhatsApp-Chat-Exporter?label=Since&color=purple)](https://wts.knugi.dev)

A customizable Android and iOS/iPadOS Whatsapp database parser that will give you the history of your Whatsapp conversations in HTML and JSON. Inspired by [Telegram Chat Export Tool](https://telegram.org/blog/export-and-more).  
> [!TIP]
> If you plan to uninstall WhatsApp or delete your WhatsApp account, please make a backup of your WhatsApp database. You may want to use this exporter again on the same database in the future as the exporter develops.

If you would like to support this project, all you need to do is to contribute or share this project! If you think otherwise and want to make a donation, please refer to the [Donation Guide](https://blog.knugi.com/DONATE).

To contribute, see the [Contributing Guidelines](https://github.com/KnugiHK/WhatsApp-Chat-Exporter/blob/main/CONTRIBUTING.md).

# Usage

> [!NOTE]
> Usage in README may be removed in the future. Check the usage in [Wiki](https://github.com/KnugiHK/Whatsapp-Chat-Exporter/wiki)
> 
> Click [here](https://github.com/KnugiHK/WhatsApp-Chat-Exporter/wiki/Android-Usage#crypt15-end-to-end-encrypted-backup) for the most trivia way for exporting from Android

First, install the exporter by:
```shell
pip install whatsapp-chat-exporter
pip install whatsapp-chat-exporter[android_backup]  :; # Optional, if you want it to support decrypting Android WhatsApp backup.
```
Then, create a working directory in somewhere you want
```shell
mkdir working_wts
cd working_wts
```

> [!TIP]
> macOS users should grant *Full Disk Access* to Terminal in the *Security & Privacy* settings before using the exporter.

## Working with Android
### Unencrypted WhatsApp database
Extract the WhatsApp database with whatever means, one possible means is to use the [WhatsApp-Key-DB-Extractor](https://github.com/KnugiHK/WhatsApp-Key-DB-Extractor). Note that the extractor only works on Android 4.0 to 13.

After you obtain your WhatsApp database, copy the WhatsApp database and media folder to the working directory. The database is called msgstore.db. If you also want the name of your contacts, get the contact database, which is called wa.db. And copy the WhatsApp (Media) directory from your phone directly.

And now, you should have something like this in the working directory.

![Android folder structure](imgs/android_structure.png)
#### Extracting
Simply invoke the following command from shell.
```sh
wtsexporter -a
```
#### Enriching Contact from vCard
The default WhatsApp contact database typically contained contact names extracted from your phone, which the exporter used to map your chats. However, in some reported cases, the database may have never been populated. In such case, you can export your contacts to a vCard file from your phone or a cloud provider like Google Contacts. Then, install the necessary dependency and run the following command from the shell:
```sh
pip install whatsapp-chat-exporter["vcards"]
wtsexporter -a --enrich-from-vcards contacts.vcf --default-country-code 852
```

### Encrypted Android WhatsApp Backup
In order to support the decryption, install pycryptodome if it is not installed
```sh
pip install pycryptodome # Or 
pip install whatsapp-chat-exporter["android_backup"] # install along with this software
```

> [!TIP]
> Crypt15 is now the easiest way to decrypt a backup. If you have the 32 bytes hex key generated when you enable End-to-End encrypted backup, you can use it to decrypt the backup. If you do not have the 32 bytes hex key, you can still use the key file extracted just like extacting key file for Crypt12 and Crypt14 to decrypt the backup.

#### Crypt12 or Crypt14
You will need the decryption key file from your phone. If you have root access, you can find it as `/data/data/com.whatsapp/files/key`. Otherwise, if you used WhatsApp-Key-DB-Extractor before, it will appear in the WhatsApp backup directory as `WhatsApp/Databases/.nomedia`.

Place the decryption key file (key) and the encrypted WhatsApp Backup (msgstore.db.crypt14) in the working directory. If you also want the name of your contacts, get the contact database, which is called wa.db. And copy the WhatsApp (Media) directory from your phone directly.

And now, you should have something like this in the working directory.

![Android folder structure with WhatsApp Backup](imgs/android_structure_backup.png)
#### Extracting
Simply invoke the following command from shell.
```sh
wtsexporter -a -k key -b msgstore.db.crypt14
```

#### Crypt15 (End-to-End Encrypted Backup)
To support Crypt15 backup, install javaobj-py3 if it is not installed
```sh
pip install javaobj-py3 # Or 
pip install whatsapp-chat-exporter["crypt15"] # install along with this software
```
Before proceeding with this method, you must first create an end-to-end encrypted backup. For detailed instructions, refer to [WhatsApp's help center](https://faq.whatsapp.com/490592613091019).

Once you have copied the backup files to your computer, place the encrypted WhatsApp backup file (msgstore.db.crypt15) into the working directory. If you also wish to include your contacts' names, obtain the contact database file, named wa.db. Additionally, copy the WhatsApp Media folder directly from your phone.

If you do not have the 32 bytes hex key (64 hexdigits), place the decryption key file (encrypted_backup.key) extracted from Android. If you gave the 32 bytes hex key, simply put the key in the shell.

Now, you should have something like this in the working directory (if you do not have 32 bytes hex key).

![Android folder structure with WhatsApp Crypt15 Backup](imgs/android_structure_backup_crypt15.png)
##### Extracting
If you do not have 32 bytes hex key but have the key file available, simply invoke the following command from shell.
```sh
wtsexporter -a -k encrypted_backup.key -b msgstore.db.crypt15
```
If you have the 32 bytes hex key, simply put the hex key in the -k option and invoke the command from shell like this:
```sh
wtsexporter -a -k 133735053b5204b08e5c3823423399aa30ff061435ab89bc4e6713969cda1337 -b msgstore.db.crypt15
```

## Working with iOS/iPadOS (iPhone or iPad)
Do an iPhone/iPad Backup with iTunes/Finder first.
* iPhone backup on Mac: https://support.apple.com/HT211229
* iPhone backup on Windows: https://support.apple.com/HT212156
* iPad backup: https://support.apple.com/guide/ipad/ipad9a74df05xx/ipados
### Encrypted iOS/iPadOS Backup
> [!NOTE]
> If you are working on unencrypted iOS/iPadOS backup, skip this.

If you want to work on an encrypted iOS/iPadOS Backup, you should install `iphone_backup_decrypt` from [KnugiHK/iphone_backup_decrypt](https://github.com/KnugiHK/iphone_backup_decrypt) before you run the `ios_media_handler.py`.
```sh
pip install git+https://github.com/KnugiHK/iphone_backup_decrypt
```
> [!NOTE]
> You will need to disable the built-in end-to-end encryption for WhatsApp backups. See [WhatsApp's FAQ](https://faq.whatsapp.com/490592613091019#turn-off-end-to-end-encrypted-backup) for how to do it.
### Extracting
To extract messages from iOS/iPadOS backups, run the following command in the shell, making sure to replace the username and device ID with the correct values. Keep in mind that there are at least two possible paths for the backups on Windows.
#### Windows
```powershell
# Possible path one
wtsexporter -i -b "C:\Users\[Username]\AppData\Roaming\Apple Computer\MobileSync\Backup\[device id]"

# Possible path two
wtsexporter -i -b "C:\Users\[Username]\Apple\MobileSync\Backup\[device id]"
```

#### Mac
```sh
wtsexporter -i -b ~/Library/Application\ Support/MobileSync/Backup/[device id]
```

## Results
After extracting, you will get this:

![Private Message](imgs/pm.png)


## Working with Business
If you are working with WhatsApp Business, add the `--business` flag to the command
```sh
wtsexporter -a --business ...other flags
wtsexporter -i --business ...other flags
```

## More options
Invoke the wtsexporter with --help option will show you all options available.
```sh
> wtsexporter --help
usage: wtsexporter [-h] [--debug] [-a] [-i] [-e EXPORTED] [-w WA] [-m MEDIA] [-b BACKUP] [-d DB]
                   [-k [KEY]] [--call-db [CALL_DB_IOS]] [--wab WAB] [-o OUTPUT] [-j [JSON]]
                   [--txt [TEXT_FORMAT]] [--no-html] [--size [SIZE]] [--avoid-encoding-json]
                   [--pretty-print-json [PRETTY_PRINT_JSON]] [--tg] [--per-chat] [--import] [-t TEMPLATE]
                   [--offline OFFLINE] [--embed-css] [--no-avatar] [--old-theme] [--headline HEADLINE] [-c]
                   [--create-separated-media] [--embed-exif] [--rename-media] [--time-offset {-12 to 14}]
                   [--date DATE] [--date-format FORMAT] [--include [phone number ...]]
                   [--exclude [phone number ...]] [--dont-filter-empty]
                   [--enrich-from-vcards ENRICH_FROM_VCARDS] [--default-country-code DEFAULT_COUNTRY_CODE]
                   [--incremental-merge] [--source-dir SOURCE_DIR] [--target-dir TARGET_DIR] [-s]
                   [--check-update] [--check-update-pre] [--assume-first-as-me] [--business]
                   [--decrypt-chunk-size DECRYPT_CHUNK_SIZE]
                   [--max-bruteforce-worker MAX_BRUTEFORCE_WORKER] [--licenses] [--no-banner]
                   [--fix-dot-files]

A customizable Android and iOS/iPadOS WhatsApp database parser that will give you the history of your
WhatsApp conversations in HTML and JSON. Android Backup Crypt12, Crypt14 and Crypt15 supported.

options:
  -h, --help            show this help message and exit
  --debug               Enable debug mode

Device Type:
  -a, --android         Define the target as Android
  -i, --ios             Define the target as iPhone/iPad
  -e, --exported EXPORTED
                        Define the target as exported chat file and specify the path to the file

Input Files:
  -w, --wa WA           Path to contact database (default: wa.db/ContactsV2.sqlite)
  -m, --media MEDIA     Path to WhatsApp media folder (default: WhatsApp)
  -b, --backup BACKUP   Path to Android (must be used together with -k)/iOS WhatsApp backup
  -d, --db DB           Path to database file (default: msgstore.db/7c7fba66680ef796b916b067077cc246adacf01d)
  -k, --key [KEY]       Path to key file. If this option is set for crypt15 backup but nothing is specified,
                        you will be prompted to enter the key.
  --call-db [CALL_DB_IOS]
                        Path to call database (default: 1b432994e958845fffe8e2f190f26d1511534088) iOS only
  --wab, --wa-backup WAB
                        Path to contact database in crypt15 format

Output Options:
  -o, --output OUTPUT   Output to specific directory (default: result)
  -j, --json [JSON]     Save the result to a single JSON file (default if present: result.json)
  --txt [TEXT_FORMAT]   Export chats in text format similar to what WhatsApp officially provided (default
                        if present: result/)
  --no-html             Do not output html files
  --size, --output-size, --split [SIZE]
                        Maximum (rough) size of a single output file in bytes, 0 for auto

JSON Options:
  --avoid-encoding-json
                        Don't encode non-ascii characters in the output JSON files
  --pretty-print-json [PRETTY_PRINT_JSON]
                        Pretty print the output JSON.
  --tg, --telegram      Output the JSON in a format compatible with Telegram export (implies --per-chat)
  --per-chat            Output the JSON file per chat
  --import              Import JSON file and convert to HTML output

HTML Options:
  -t, --template TEMPLATE
                        Path to custom HTML template
  --offline OFFLINE     Relative path to offline static files
  --embed-css           Embed the Tailwind runtime directly in each HTML file
  --no-avatar           Do not render avatar in HTML output
  --old-theme           Use the old Telegram-alike theme (Deprecated)
  --headline HEADLINE   The custom headline for the HTML output. Use '??' as a placeholder for the chat
                        name

Media Handling:
  -c, --move-media      Move the media directory to output directory if the flag is set, otherwise copy it
  --create-separated-media
                        Create a copy of the media seperated per chat in <MEDIA>/separated/ directory

Media Timestamp Options:
  --embed-exif          Embed message timestamp in EXIF data of media files (requires piexif/Pillow)
  --rename-media        Rename media files with timestamp prefix (YYYY-MM-DD_HH-MM-SS_filename)

Filtering Options:
  --time-offset {-12 to 14}
                        Offset in hours (-12 to 14) for time displayed in the output. Defaults to the local time zone
  --date DATE           The date filter in specific format (inclusive)
  --date-format FORMAT  The date format for the date filter
  --include [phone number ...]
                        Include chats that match the supplied phone number
  --exclude [phone number ...]
                        Exclude chats that match the supplied phone number
  --dont-filter-empty   By default, the exporter will not render chats with no valid message. Setting this
                        flag will cause the exporter to render those. This is useful if chat(s) are
                        missing from the output

Contact Enrichment:
  --enrich-from-vcards ENRICH_FROM_VCARDS
                        Path to an exported vcf file from Google contacts export. Add names missing from
                        WhatsApp's default database
  --default-country-code DEFAULT_COUNTRY_CODE
                        Use with --enrich-from-vcards. When numbers in the vcf file does not have a
                        country code, this will be used. 1 is for US, 66 for Thailand etc. Most likely use
                        the number of your own country

Incremental Merging:
  --incremental-merge   Performs an incremental merge of two exports. Requires setting both --source-dir
                        and --target-dir. The chats (JSON files only) and media from the source directory
                        will be merged into the target directory. No chat messages or media will be
                        deleted from the target directory; only new chat messages and media will be added
                        to it. This enables chat messages and media to be deleted from the device to free
                        up space, while ensuring they are preserved in the exported backups.
  --source-dir SOURCE_DIR
                        Sets the source directory. Used for performing incremental merges.
  --target-dir TARGET_DIR
                        Sets the target directory. Used for performing incremental merges.

Miscellaneous:
  -s, --showkey         Show the HEX key used to decrypt the database
  --check-update        Check for updates (require Internet access)
  --check-update-pre    Check for updates including pre-releases (require Internet access)
  --assume-first-as-me  Assume the first message in a chat as sent by me (must be used together with -e)
  --business            Use Whatsapp Business default files (iOS only)
  --decrypt-chunk-size DECRYPT_CHUNK_SIZE
                        Specify the chunk size for decrypting iOS backup, which may affect the decryption
                        speed.
  --max-bruteforce-worker MAX_BRUTEFORCE_WORKER
                        Specify the maximum number of worker for bruteforce decryption.
  --licenses            Print the bundled third-party license notices (Nuitka standalone binary only)
  --no-banner           Do not show the banner
  --fix-dot-files       Fix files with a dot at the end of their name (allowing the outputs be stored in
                        FAT filesystems)

WhatsApp Chat Exporter: 0.14.0 Licensed with MIT. See https://wts.knugi.dev/docs?dest=osl for all open
source licenses.
```

# Verifying Build Integrity

To ensure that the binaries provided in the releases were built directly from this source code via GitHub Actions and have not been tampered with, GitHub Artifact Attestations is used. You can verify the authenticity of any pre-built binaries using the GitHub CLI.

> [!NOTE]
> Requires version 0.13.0 or newer. Legacy binaries are unsupported.

### Using Bash (Linux/WSL/macOS)

```bash
for file in wtsexporter*; do gh attestation verify "$file" -R KnugiHK/WhatsApp-Chat-Exporter; done
```

### Using PowerShell (Windows)

```powershell
gci "wtsexporter*" | % { gh attestation verify $_.FullName -R KnugiHK/WhatsApp-Chat-Exporter }
```


# Python Support Policy

This project officially supports all non-EOL (End-of-Life) versions of Python. Once a Python version reaches EOL, it is dropped in the next release. See [Python's EOL Schedule](https://devguide.python.org/versions/).


# Legal Stuff & Disclaimer

This is a MIT licensed project.

The Telegram Desktop's export is the reference for `whatsapp_old.html` in this repo.

`bplist.py` was released by Vladimir "Farcaller" Pouzanov under MIT license.

Please also refer to any files prefixed with `LICENSE` to obtain copies of the various licenses.

WhatsApp Chat Exporter is not affiliated, associated, authorized, endorsed by, or in any way officially connected with the WhatsApp LLC, or any of its subsidiaries or its affiliates. The official WhatsApp LLC website can be found at https://www.whatsapp.com/.
