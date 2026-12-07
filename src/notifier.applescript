-- Log Sorter notifier: shows queued notifications with the Log Sorter icon.
-- The watcher writes one file per notification into "notify-queue" next to
-- this app (line 1: title, line 2: message), then opens the app in the
-- background. macOS shows the notification as coming from this app, so it
-- gets the app's icon and its own entry in System Settings > Notifications.

on run
	set q to do shell script "dirname " & quoted form of (POSIX path of (path to me)) & " | sed 's|/$||'"
	set q to q & "/notify-queue"
	repeat 2 times -- second pass picks up anything queued while the first ran
		set names to paragraphs of (do shell script "ls -1 " & quoted form of q & " 2>/dev/null | grep '\\.txt$' | sort || true")
		repeat with n in names
			if (n as text) is not "" then
				set p to q & "/" & n
				try
					set lns to paragraphs of (do shell script "cat " & quoted form of p)
					set t to "Log Sorter"
					set m to ""
					if (count of lns) > 0 then set t to item 1 of lns
					if (count of lns) > 1 then set m to item 2 of lns
					display notification m with title t
				end try
				do shell script "rm -f " & quoted form of p
			end if
		end repeat
		delay 0.3
	end repeat
end run
