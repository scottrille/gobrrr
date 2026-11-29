"""gobrrr: signal-to-market correlation research with a simulated trading book."""

import logging

# httpx logs every request URL at INFO. The EODData and FRED keys travel in the query
# string, so that line must never be written, whatever the application's log level is.
logging.getLogger("httpx").setLevel(logging.WARNING)
