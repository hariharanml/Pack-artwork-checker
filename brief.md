# Project 03: Pack artwork checker and version tracker

## The situation

Before a new product pack goes to print, its artwork (the flat design of the box or label) is checked by the design, brand, regulatory and quality teams, and then by the print vendor. Today this happens over WhatsApp and email:

- Files get lost in chats. Nobody is sure which version is final.
- Each round of changes takes days, because people don't know it's their turn.
- Reviewers check every label by eye. One missing mandatory detail, such as net quantity, MRP or the manufacturer's address, can stop a whole batch from being sold, and fixing a printed batch is expensive.

## The outcome we want

- A reviewer finds out **within minutes, not days**, whether an artwork is safe to print, and exactly what's wrong and where if it isn't.
- Everyone can see each artwork's **full version history**: which version is final, who approved or rejected each version and why, who it's waiting on now, and how long each step took.
- The history can be **trusted**: nobody can quietly change an approval after the fact.

How the checking works, and which parts use fixed rules versus AI, is your design decision. Explain why in your BUILD_LOG.

## What we give you

In the `data/` folder:

- `rules.md`: a plain-language rule sheet (what must be on every pack, minimum sizes, claim words that aren't allowed).
- `product_master.csv`: the correct details for 8 products: name, net quantity, MRP, ingredients in order, approved claims.
- `artworks/`: 13 artwork images (front and back panels). Some are correct. Some have problems. `A02_v2` is a revised version of `A02`.

## Required output

Your app must be able to export a check report for any artwork. For the 12 numbered artworks (A01–A12), put the results in your repo as **`output/check_results.csv`** with these columns:

```
artwork,error_type,detail
```

One row per problem found. An artwork with no problems gets one row with `error_type` = `NONE`. Use your own UPPER_SNAKE_CASE labels for `error_type`.

## How we'll test it

- We'll compare your `check_results.csv` with our list of the problems in each artwork: what you catch, what you miss, and false alarms on correct artworks.
- We'll upload an artwork you haven't seen.
- We'll take one product through a full review: upload v1, have reviewers in different roles reject it with comments, upload v2, approve it through every step. Then we'll check the history, the timings and the permissions. For example, can a designer approve their own artwork?

## Limits

- The tool supports human reviewers. It never marks an artwork "ready to print" without the required human approvals.
- Every automated finding must say which rule it relates to.
