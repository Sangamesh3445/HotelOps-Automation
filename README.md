# HotelOps — autonomous hotel operations

HotelOps is a local Python controller for a simulated 20-room hotel. It uses the supplied REST API to make room assignments, respond to guest messages, schedule housekeeping and repairs, and respond to operational notices.

## Start here (Windows / VS Code)

No third-party dependencies are required. Use Python 3.9+.

1. Extract the project ZIP into a new folder.
2. Open the **hotel-ops** folder in VS Code and open a PowerShell terminal there.
3. Verify Python is installed:

   ```powershell
   python --version
   ```

   If needed, use `py` instead of `python` in every command.

4. Create your local private configuration:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

   Replace only the placeholder after `HOTEL_API_KEY=` with your own assessment key. Save and close Notepad. The key is not included in the supplied project or printed by the program.

5. Run the offline regression tests:

   ```powershell
   python -m unittest -v test_hotel.py
   ```

6. Optional API connectivity and schema check (read-only; does not start a day):

   ```powershell
   python hotel.py inspect
   ```

7. On the assessment webpage, click **Start a practice day (12 minutes)** and immediately execute:

   ```powershell
   python hotel.py
   ```

   Keep the terminal open and watch the logs. The controller should stop when the API reports that the simulated day is finished. Do not close it during the simulation.

8. Review the practice score and errors on the assessment website. Check `runtime/state.json`, `runtime/notices.txt` and the latest `runtime/run-*.log` locally. Test again after making improvements.
9. Only after a successful practice run and review, click **Start the final run (30 minutes)** and immediately run `python hotel.py` again. Start a fresh controller for every new day.

## How the controller works

```text
                  Hotel API
      status / events / bookings / rooms
                       |
                       v
          Event cursor + current state
                       |
                       v
        +--------------+--------------+
        |              |              |
    Room allocation   Messages   Notice handling
        |              |              |
        +---------+----+--------------+
                  |
       Cleaning + repair scheduling
                  |
                  v
    assign / clean / repair / reply
                  |
          Logs + local checkpoint
```

- **API layer:** Bearer authentication, JSON requests, minimum 0.24 second spacing (under five requests per second), timeouts, rate-limit backoff and error handling.
- **Event ingestion:** The event cursor is paginated. Events reconcile booking changes, arrivals and cancellations against the hourly booking report.
- **Room matching:** Empty, clean, suitable rooms only; room capacity cannot be reduced; step-free bookings require floor 1. Explicit room and floor preferences influence ranking. Spare accessible and larger rooms are preserved where possible. Guests wait and are retried when a room is unavailable.
- **Housekeeping:** Dirty unoccupied rooms are prioritized; at most two cleaners are dispatched concurrently. Cleaning work is reconciled with live room and completion events.
- **Message handling:** Multi-label classification for the eight supported topics. Safety and refunds are escalated; other messages are not. Responses never approve a refund. Maintenance requests enter a prioritized one-person queue.
- **Notice handling:** Notices are immediately printed and saved locally. Clear room/floor closures, evacuation and basic cleaning/repair requests can be recognized automatically. Unknown or ambiguous notices require human review. No arbitrary notice text is executed as code.
- **Recovery:** Same-day checkpoint persists the event cursor, pending actions and important state. Failed network requests are retried cautiously.

## Responding to a notice during a run

The notice is worth 25 points. Watch for **NOTICE** in the terminal and read its complete text and deadline.

Keep the main process open. In a **second terminal**, from the same folder, submit a command as appropriate. Commands are queued and processed by the controller at the same rate limit. The following are examples, not assumptions about the real notice:

| Command | Effect |
|---|---|
| `python hotel.py command evacuate --floor 3` | Block floor 3 and relocate current guests to suitable, clean alternatives. |
| `python hotel.py command evacuate --room 304` | Evacuate one room and keep it unavailable. |
| `python hotel.py command block --room 304` | Prevent new assignments to room 304. Does not move anyone. |
| `python hotel.py command unblock --room 304` | Reopen the room if the notice allows it. |
| `python hotel.py command clean --room 304` | Make an empty dirty room a cleaning priority. |
| `python hotel.py command repair --room 304` | Queue an urgent repair. |
| `python hotel.py command assign --booking B123 --room 204` | Attempt a specific validated room assignment. Replace example IDs. |
| `python hotel.py command pause` | Pause automatic actions while still polling hotel API. |
| `python hotel.py command resume` | Resume automatic actions. |
| `python hotel.py command reply --message M123 --topics safety,room_problem --text "Please contact reception urgently."` | Reply once to a pending message (use real message ID and appropriate text). |

The controller still enforces occupancy, cleanliness, capacity and accessibility for manual assignments. Cleaning/repair commands schedule work rather than bypassing resource limits. Some notice requirements may need a different code change or manual API operation.

If you need to stop the process and edit the code **during the same day**, press Ctrl+C, save the change, then run:

```powershell
python hotel.py run --resume
```

Do not use `--resume` to start a new practice day or the final day.

## Files

- `hotel.py` — controller and CLI.
- `test_hotel.py` — mocked API tests of matching, stale events, message topics, resource limits, notice evacuation, pagination and restart.
- `.env.example` — placeholder configuration only.
- `.gitignore` — excludes private API key, local state, logs, and temporary files.
- `runtime/` — generated only while running locally; not for GitHub.

## Test and validation status

The offline suite covers important controller decisions, but is not a substitute for a real practice run. The implementation is based on the written API contract; the real response envelopes, exact message wording, status values and surprise notice behavior must be confirmed in practice. Natural-language classification is rule-based, so previously unseen phrasing may require tuning. Unknown hotel facts such as exact corridor layout, elevator positions, breakfast times, or acoustic properties are not invented. Exact reply text is intentionally cautious.

## GitHub submission

After testing, create a new GitHub repository named e.g. `hotel-ops-automation`. Review the assessment's repository visibility requirements. From the source folder:

```powershell
git init
git add hotel.py test_hotel.py README.md .env.example .gitignore
git status
git commit -m "Build event-driven hotel operations controller"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/hotel-ops-automation.git
git push -u origin main
```

Replace the example repository URL with your actual GitHub repository URL. Check the repository on GitHub. Do **not** commit `.env`, runtime data, assessment credentials, screenshots containing keys, or private assessment materials. Submit the repository URL as instructed by the assessment portal.

## Your video (after the final run)

Show your actual project structure, terminal logs and assessment result, without revealing the API key. Explain the business problem (automating hotel operations while enforcing service constraints), why you chose Python and a lightweight rule-driven engine, room allocation, event reconciliation, housekeeping, repair and escalation, and how you handled the surprise notice. Describe actual limitations and results; do not claim a score or feature you did not achieve.
