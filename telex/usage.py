USAGE = """telex TOOL key=value...

  telex chats unread=true messages=5            who wrote, with the last messages
  telex read chat=@name limit=100               a chat; any tool gives its whole answer
  telex search query="invoice OR contract"      every chat at once
  telex send chat=@name text=-                  "-" takes the value from stdin
  telex send chat=@name files=a.jpg,b.pdf       local files
  telex file chat=@name message_id=5 to=x.jpg   "to=-" writes to stdout
  telex file chat=@name message_id=5,7,9 to=folder   files of up to 100 messages at once
  telex file chat=@name message_id=5 album=true to=folder
  telex file chat=@name story_id=7 to=folder    a story; list them: read chat=@name stories=now
  telex draft_message chat=@name text=-         words for the input field; nothing is sent
  telex act react chat=@name message_id=5 emoji=👍   actions: telex help act
  telex --plain batch calls=- < calls.json      up to 10 independent reads in parallel, except file:
                                                a JSON array of {"tool", "args"}. Even with exit code 0,
                                                check answers[].error and stop if asked to wait.
  telex run < calls.jsonl                       in order, one {"tool", "args"} per line
  telex send chat=@name text=- --once=KEY       for a program that may repeat itself: the same command with
                                                the same KEY is done once in 24 h and gives the first
                                                answer; a refused one is tried again; a restart forgets
  telex status | help [TOOL]
  telex watch [chat=@name...] [--run 'command'] news as they come; see: telex watch --help
  telex history [check [ID...]]                 how much of the past is here; check counts it again in Telegram
  telex setup | start | stop | skill | uninstall | --version     managing Telex: telex setup --help
Exit code: 0 done, 1 refused or failed, 3 Telex is not running, 5 Telegram asks to wait.
`--plain` drops the ⟦ ⟧ marks around chat text. From another machine: ssh HOST telex ...
"""
