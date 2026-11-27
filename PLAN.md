# Description

Hypothesis: there is a correlatable relationship between signals available in the world at large and predictable outcomes
in the stock market. For example - a tweet from an elected official, an Edgar filing for a company, the way a company
executive speaks or the tone of their voice or writing before earnings, etc. These correlations may be nearly instantaneous
from the time of being made public, or may take hours, days, weeks or longer to develop. 

This project will combine deterministic code scaffolding with an LLM agent engine to monitor publicly available
information (the "signals") and look for those correlations between those signals and subsequent changes in the stock market
so that we can profit from our predictive powers.

The deterministic code scaffolding will be used to record and manage signal sources, record & manage hypotheses,
place and track virtual dollar bets on correlation outcomes, and manage a virtual exchange for testing and validating
correlations and hypotheses over time. This system needs to have a crisp, interesting, modern, compelling visual layer
so that the human using it can engage and contribute or suggest other correlations and hypotheses, as well as track the
status and success / failure rate of existing correlations and hypotheses. This visual layer is also the primary way
that the human will interact with the LLM agent at the core.

The LLM agent's job is to continuously and on a configurable schedule (a) identify new sources of signals and if it
can't access or pull data from the source itself, to communicate the need to the human (b) identify hypotheses about correlations
between signals and outcomes, and manage, adjust and fine-tune those correlations over time including to reject and prune them
when they fail (c) place trades with virtual US Dollars on its own simulated exchange when it believes it can predict a
trading outcome from the changing signals & its hypothesized correlations 

A correlation is of the nature "if these one of more signals occur, then this stock market outcome is likely to occur". This
forms a hypothesis that can be predicted, tested, and traded on. The outcome does not have to be immediately, but it does have
to be forward looking.

You do not have guardrails on what signals you should consider - you should consider all possible signals creatively and
exhaustively. You should be continuously and creatively trying to find new signals. The signals can be anything - news feeds,
social posts, SEC filings, nuances in the language and grammar of company or government posts, the time of day, current 
events, cycles of the moon, etc.

# Getting Started

To seed this project:
- The `data/` folder contains CSV files in subfolders by YYYY year. Each file in each subfolder follows
the naming convention INDEX_YYYYMMDD.txt and is a CSV file with a header. It contains pricing and other high/low
data for that day for all tracked equities
- The `data/Symbols_INDEX.txt` contains symbols and the description of the symbol used in all of the INDEX_*.txt files
- `./.env.secret` contains the API key in `EODDATA_API_KEY` for accessing a service's real-time stock data feed per the
API defined at `https://api.eoddata.com/openapi/v1.json`, which is an OpenApi Specification File
- It's possible I can download other data from this service if needed

# Guardrails

1. You WILL NOT execute any trades yourself with money. All trades will be simulated with virtual money
2. The subscription limits on the API with the API_KEY are: 100k API calls per day, 200 API calls per minute, up to 1 year
of historical intraday data, up to 10 years of historical end of data data, 
3. Initially the LLM agent engine will be run in a local Claude Code session to take advantage of the subscription I have and
the power of the Anthropic models. Eventually the LLM agent engine will run on local hardware, such as a Mac M5 Ultra 256GB system.
