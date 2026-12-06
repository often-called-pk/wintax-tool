# WinTAX ECU Downloader: user guide

This app downloads the recorded data from your Marelli F4 ECU to your PC. You do
not need any programming knowledge. You set a few things, you click two buttons,
and you send one file back.

## Before you start

1. Use a Windows PC.
2. Connect the PC to the car or the ECU with an Ethernet cable. A direct cable or
   a small switch is fine.
3. Set the PC wired network adapter to the ECU network. Use a fixed address such
   as `192.168.111.10` with mask `255.255.255.0`. The ECU is at
   `192.168.111.254`. Ask your team if you do not know how to set the address.
4. Turn on the ECU.
5. Close the WinTAX program. Two programs cannot use the ECU at the same time.

## Step 1: Open the app

Double-click `WinTAX-ECU-Downloader.exe`. Windows can show a blue box, "Windows
protected your PC". Click "More info", then "Run anyway". The app is new and
unsigned, so Windows warns one time. The window opens with two tabs: Download and
Advanced. The Download tab opens first. Steps 2 to 5 and Step 7 use the Download
tab.

## Step 2: Set the ECU IP address

The ECU IP box on the Download tab shows `192.168.111.254`. This is the normal address. Change it only
if your team told you a different address.

## Step 3: Choose the output folder

Click Browse next to Output folder. The Advanced tab has the same Output folder
box. Both boxes always show the same folder. Pick an empty folder, for example a new folder
on your Desktop. The app writes the data, the logs, and the result file here. Use
a separate output folder for each car or each session. This keeps the results
apart.

## Step 4: Test the connection

Click Test connection. The app looks for the ECU. If Windows asks to allow the app
on the network, allow it on private networks.

- The app shows the ECU name and state. The connection works. Go to Step 5.
- The app shows that no ECU was found. Check the cable, the ECU power, the PC
  address, and the ECU IP box. Close WinTAX. Then click Test connection again.

## Step 5: Download the data

1. Click Download.
2. Read the message. The download arms the ECU and stops its logger while it runs.
   The app downloads every lap on the ECU. Click Yes to continue.
3. Wait. The status line shows the lap that downloads now, for example "Lap 5 of 30".
   The log shows the data rate. Do not unplug the cable. Many laps can take a few
   minutes.
4. The app shows the result when the download finishes, for example "Downloaded 30 of
   30 laps".

The app writes each download in a new folder inside the `download` folder of your
output folder. Each lap gets its own folder in `laps`.

The ECU memory is a ring. New laps write over the oldest laps. The app skips the laps
that newer laps wrote over, because their data is gone. The result shows the number of
skipped laps.

If the app shows that the download is partial, some laps did not finish. The app
continues with the next lap when one lap fails. The laps that finished stay on the
disk. Keep the log and send it with the zip.

Do not close the app while a download runs. If you close it, the app stops the
download and releases the ECU first. This can take up to 15 seconds.

## Step 6 (optional): Decode or decrypt the data

Use the Advanced tab only if your team asked for it. The Output folder box on this
tab is the same box as on the Download tab.

To decode the data:

1. Click Browse file or Browse folder next to Input.
2. Pick a `cableData.ztx` file, or a folder that holds lap folders. To decode a
   download, pick its folder inside the `download` folder.
3. Click Decode.

The Decode button turns each file into tables (CSV) and a MATLAB file. The app
writes them in the `decoded` folder inside your output folder.

To decrypt the data:

1. Click Browse file next to Input.
2. Pick one `cableData.ztx` file. Decrypt does not accept a folder.
3. Click Decrypt.

The Decrypt button opens the protected `.ztx` file. The app writes the plain files
that were inside it in the `decrypted` folder inside your output folder. The app
does not change the input file. Choose an output folder outside the folder of the
`.ztx` file. The app refuses an output folder in that folder. The Package to send step does not put the `decrypted` folder in
the zip.

## Step 7: Send the result back

1. Open the Download tab. Click Package to send. The app makes one zip file in your output folder.
2. The app opens the folder and shows the zip name.
3. Send that one zip file to the person who gave you this app.

The zip can be large, about 100 MB or more. Email can reject a file this big. Use
a file share or a USB drive if the zip is too big for email. The app sends nothing
on its own. You choose when to send the zip.

## Where the logs are

The app writes logs in the `logs` folder inside your output folder. Each run has a
`.log` file and a `run_*.json` file. These files help the team find any problem.
The Package to send step already puts them in the zip. The logs can include your
Windows user name inside file paths. This is normal.

## Common problems

- No ECU found. Check the cable. Check the ECU power. Check the PC address and the
  ECU IP box. Close WinTAX.
- The download stops early or shows an error. Read the message for the cause. Try
  Download again. Keep the log file and send it with the zip.
- The app will not open. If Windows shows the blue "Windows protected your PC"
  box, click "More info", then "Run anyway".
