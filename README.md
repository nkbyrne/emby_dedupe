# dry run, just report groups and winners
python3 emby_dedupe.py --emby-url http://emby.lan:8096 --api-key YOUR_KEY --base-path /storage-pool/media/films --debug-groups

# act, move worse copies to quarantine
python3 emby_dedupe.py --emby-url http://emby.lan:8096 --api-key YOUR_KEY \
  --base-path /storage-pool/media/films --prefer-4k --delete --trash-dir /storage-pool/media/quarantine

# act, permanently delete losers, be careful
python3 emby_dedupe.py --emby-url http://emby.lan:8096 --api-key YOUR_KEY \
  --base-path /storage-pool/media/films --delete --hard-delete
