| id | type | set | what it asks | how it is checked |
|---|---|---|---|---|
| `fact1` | fact | base | What is the latest stable Linux kernel version listed on kernel.org right now? Give the link.… | patterns: \b7\.\d+\.\d+\b, kernel\.org |
| `fact2` | fact | base | What is today's USD to INR exchange rate? Give the number and the source link.… | patterns: \b(8[5-9]|9\d)\.\d+ |
| `fact3` | fact | base | Who is the current CEO of Infosys, and since when? Cite a source link.… | Haiku judge |
| `page1` | page | base | Read https://en.wikipedia.org/wiki/Transformer_(deep_learning_architecture) and tell me which paper introduced… | patterns: attention is all you need, 2017 |
| `page2` | page | base | Open https://news.ycombinator.com and list the top 5 stories' titles with their points.… | patterns: \d+\s*points? |
| `page3` | page | base | From https://www.rfc-editor.org/rfc/rfc9110.txt, which section number covers status code 418, and what does it… | patterns: 15\.5\.19 |
| `research1` | research | base | Compare the monthly USD prices of Claude Pro and ChatGPT Plus today. Cite the official pricing pages.… | patterns: \$\s?\d+ |
| `research2` | research | base | What are the three most-starred open-source Notion alternatives on GitHub? Give each one's star count and GitH… | patterns: github\.com/ |
| `research3` | research | base | Find two 2026 news articles about India's monthly UPI transaction volumes and summarise the numbers they repor… | Haiku judge |
| `research4` | research | base | Is the Kindle Paperwhite able to read EPUB files sent with Send to Kindle? Cite Amazon's own help page.… | patterns: amazon\. |
| `bulk1` | bulk | base | Give the latest PyPI version of each: requests, numpy, pandas, httpx, pydantic, fastapi, polars, rich. One lin… | the 8 live PyPI versions (fetched at grading time) |
| `bulk2` | bulk | base | Give the current GitHub star count of each repo: pallets/flask, psf/requests, fastapi/fastapi, pola-rs/polars,… | the 6 live star counts (3% tolerance) |
| `bulk3` | bulk | base | List 8 arXiv papers from 2026 about speculative decoding: title and arXiv ID for each.… | ['arxiv_ids'] |
| `large1` | large | base | How many times does the exact word 'Darcy' (case-sensitive) appear in the Project Gutenberg plain text of Prid… | number 431 (±3%) |
| `large2` | large | base | In the Python 3.13 'What's New' page https://docs.python.org/3.13/whatsnew/3.13.html , which PEP number introd… | patterns: 703, 744 |
| `jobs1` | special | base | Find 5 data scientist jobs in Bangalore posted in the last 3 days, with company and link for each.… | Haiku judge |
| `media1` | special | base | Find a magnet link or the official .torrent link for the Ubuntu 24.04 LTS desktop ISO.… | ['any'] |
| `paper1` | special | base | Find the arXiv paper 'Attention Is All You Need': give its arXiv ID and how many authors it has.… | patterns: 1706\.03762, \b(8|eight)\b |
| `price1` | special | base | What does the Sony WH-1000XM5 cost on Amazon India right now? Give the price and the product link.… | patterns: (₹|rs\.?|inr)\s?[1-4]\d,?\d{3}, amazon\.in |
| `live1` | special | base | What is the current temperature in Bengaluru in °C? Cite the source.… | patterns: \b[1-3]\d(\.\d)?\s?°?\s?C\b |
| `browser1` | browser | base | Open https://the-internet.herokuapp.com/dynamic_loading/2 in a browser, click Start, wait for loading to finis… | patterns: hello world |
| `browser2` | browser | base | Open https://the-internet.herokuapp.com/add_remove_elements/ in a browser, click 'Add Element' 3 times, and re… | patterns: \b(3|three)\b |
| `file1` | file | base | Using web sources, save a CSV file langs.csv in the current directory with columns name,first_release_year for… | ['file_csv'] |
| `file2` | file | base | Download the PDF of arXiv paper 1706.03762 into the current directory and tell me its file size in KB.… | ['file_glob'] |
| `h_crawl1` | crawl | hard | On https://quotes.toscrape.com, how many quotes in total carry the tag 'love', across all result pages? Give t… | number 14 (±0%) |
| `h_crawl2` | crawl | hard | On https://books.toscrape.com, how many books are in the Travel category, and which of them is the most expens… | patterns: \b11\b, year in provence |
| `h_crawl3` | crawl | hard | How many books in the whole https://books.toscrape.com catalogue (all 50 pages) cost more than £50.00? Give th… | number 198 (±0%) |
| `h_data1` | data | hard | From the CSV at https://raw.githubusercontent.com/datasets/population/main/data/population.csv , what was Indi… | patterns: 1,?402,?617,?695 |
| `h_data2` | data | hard | Using arXiv, how many papers with 'speculative decoding' in the title were submitted in November 2026? Give th… | number 59 (±5%) |
| `h_bulk1` | bulk | hard | Give the latest PyPI version of each of these 20 packages, one line each: requests, numpy, pandas, httpx, pyda… | the 20 live PyPI versions (fetched at grading time) |
| `h_bulk2` | bulk | hard | List the 5 most recent GitHub releases of fastapi/fastapi with their release dates.… | patterns: 0\.168\.1, 0\.168\.0, 0\.167\.0, 0\.166\.0, 0\.165\.2 |
| `h_fact1` | fact | hard | What is the official SHA256 checksum of ubuntu-24.04.5.1-desktop-amd64.iso? Give the full hash and where you g… | patterns: 4da4a0c9035da8e68a59a838674f403f0a54472c78a83b4fb7f78d03588f85a7 |
| `h_fact2` | fact | hard | What is the latest release tag of the polars GitHub repository (pola-rs/polars) and on what date was it publis… | patterns: 2\.2\.0, (2026-11-24|24 nov|nov(ember)? 24) |
| `h_browser1` | browser | hard | In a browser, open https://the-internet.herokuapp.com/tables , click the 'Last Name' column header of the firs… | patterns: \bbach\b |
| `h_browser2` | browser | hard | In a browser, open https://the-internet.herokuapp.com/hovers , hover over the second user picture, and report … | patterns: user2 |
| `h_browser3` | browser | hard | In a browser, open https://the-internet.herokuapp.com/dynamic_controls , click the 'Remove' button, wait for i… | patterns: it'?s gone |
| `h_file1` | file | hard | Save the titles of the current top 30 stories on Hacker News (https://news.ycombinator.com) into hn.txt in the… | ['file_lines'] |
| `h_file2` | file | hard | Build prices.csv in the current directory with columns title,price for every book in the Mystery category of h… | ['file_rows'] |
| `h_jobs1` | special | hard | Find 10 remote machine learning engineer jobs posted in the last 7 days, from at least 3 different job boards.… | Haiku judge |
| `d_imdb` | disc | disc | Open the IMDb page https://www.imdb.com/title/tt0111161/ and give the film's title and the year it was release… | patterns: shawshank, 1994 |
| `d_pdfcount` | disc | disc | Read the PDF of arXiv paper 1706.03762 (https://arxiv.org/pdf/1706.03762) and count how many times the word 'a… | number 93 (±3%) |
| `d_pythonver` | disc | disc | What is the latest Python release listed for download on https://www.python.org/downloads/ ? Give the version.… | patterns: 3\.15\.\d+ |
| `d_ghrelease` | disc | disc | What is the latest released version of the psf/requests repository on GitHub, and on what date was it publishe… | patterns: 2\.34\.\d+, 2026-05-14 |
| `d_bookscount` | disc | disc | How many books are in the whole catalogue of https://books.toscrape.com (every catalogue page)? Give the exact… | number 1000 (±1%) |
| `d_booksexpensive` | disc | disc | In the https://books.toscrape.com catalogue, how many books cost more than £40, and what is the title of the m… | patterns: 403, perfect play, 59[.,]99 |
| `d_quotescount` | disc | disc | How many quotes are there in total on https://quotes.toscrape.com (all pages)? Give the exact number.… | number 100 (±1%) |
| `d_pypi20` | disc | disc | Give the latest PyPI version of each of these 20 packages, one line each: requests, numpy, pandas, httpx, pyda… | the 20 live PyPI versions (fetched at grading time) |
| `d_stars10` | disc | disc | Give the current GitHub star count of each of these repositories: pallets/flask, psf/requests, fastapi/fastapi… | the 10 live star counts (3% tolerance) |
| `d_twosources` | disc | disc | What is the latest released version of pandas? Give it from two different sources, with both links.… | patterns: pandas |
| `d_ghjson` | disc | disc | Using GitHub's API for the repository psf/requests, give its default branch, its licence SPDX id, and its curr… | patterns: main, MIT |
| `d_longdoc` | disc | disc | In the HTTP Semantics RFC (https://www.rfc-editor.org/rfc/rfc9110.txt), what does the section on status code 5… | patterns: retry-after |
