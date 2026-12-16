# ICAI Seat Alerts

Get a phone notification the moment an ICAI batch is added, its seats change, or it disappears (full / closed).
It only reads the public ICAI "Launch Batch Details" page. It never logs in and never registers anyone,
so keep your own ICAI login ready and register quickly when an alert arrives.

## For friends - 30 seconds, no account, no technical steps

1. Install the free **ntfy** app (Play Store / App Store).
2. Open it, tap **+**, type the **topic name** you were sent, tap **Subscribe**.
3. Allow notifications. Done.

You will get a short "NOW WATCHING" message straight away, a "still alive" message every morning,
and an alert whenever something changes for your centre and course.

## For the owner - add a friend in 1 minute

1. Ask your friend for: **region, centre (the "Pou" name on the ICAI page), course and, if they want one attempt only, the dates** (the earliest and latest start date of the batches they would take).
2. Make up a topic name for them, 6-64 letters/digits/dashes, hard to guess, for example `icai-vellore-orientation-m4q8z2`.
3. In GitHub open **watchlist.txt**, click the pencil icon, add one line and click **Commit changes**:

   ```
   Southern | Vellore | Orientation | icai-vellore-orientation-m4q8z2
   ```

   To limit a friend to one attempt, add a date range at the end. Only batches that **start inside the range** will alert them:

   ```
   Southern | Vellore | Orientation | icai-vellore-orientation-m4q8z2 | 12/01/2027 - 28/02/2027
   ```

   Format: `Region | Centre | Course | Topic | Dates (optional)`. Dates are day/month/year and can be a single date
   (batches from that date are marked TARGET) or a range (only batches starting in the range are watched).
   When a friend's dates change, edit their line; they get a fresh "NOW WATCHING" message for the new range.
   Short course names such as `Orientation` work when they match only one course. Use `me` as the topic for your own phone.
   Several friends with the same centre and course can share one topic.
4. Send the friend this message (change the topic name):

   > Install the free ntfy app, tap +, enter the topic `icai-vellore-orientation-m4q8z2` and tap Subscribe.
   > You will get an alert when a batch opens or seats change at Vellore for the Orientation course.

The watcher re-reads the list on every check, so the new line starts working in about 5 minutes, with no restart.
If the centre or course is spelled wrongly, you (not your friends) get a message listing the names that really exist.

## Good to know

- Topic names work like a shared password: anyone who knows one can read (and could post to) that topic.
  Alerts contain only public batch information. Use a random-looking name and share it only with that friend.
- Every different region/centre/course is one more page visit per check. The watcher uses up to 3 browsers at once, and it checks entries that keep showing no batches more quickly, so about 8 to 12 different combinations fit comfortably inside the 2-minute interval. Beyond that, checks take longer than 2 minutes.
- Please don't lower the interval below 2 minutes. Too many requests can get GitHub's servers blocked by ICAI for everyone.
- Everything depends on GitHub Actions and on ICAI not blocking GitHub's servers. It can be delayed or fail, so also check the ICAI site yourself around the expected opening.
