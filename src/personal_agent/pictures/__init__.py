"""Pictures in the chat (FRE-2006).

The tool ``show_pictures`` searches Brave Image Search, fetches each picture on the server, writes it
new as WebP, and stores it for the owner of the conversation. The app loads it from the gateway only.

* :mod:`decode`: bounded decode of untrusted bytes into a clean WebP.
* :mod:`download`: bounded download of one picture through the guarded client.
* :mod:`search`: the Brave Image Search request and its parser.
* :mod:`store`: the table ``chat_pictures`` (rows, bytes, per-user reads, retention).
"""
