# Desensitisation Checklist

Run this checklist over **every** file, screenshot, post, and message
derived from this pack before it leaves your machine. A single failed
item blocks publication until it is fixed and the check is re-run.

The sensitive strings themselves are deliberately **not** written in
this checklist. They are described by category, so that the checklist
can be published alongside the pack without leaking them.

## Values that must never appear

- [ ] No real UUID from any live deployment (only the all-zero
      placeholder format example, or a visibly fake value).
- [ ] No real exit IP, in full. Masked forms only: `*.*.*.*`, or at
      most a broad network prefix with the host part removed.
- [ ] No real landing IP that was pinned or tested.
- [ ] No real landing-pool hostname, of any provider, in any file,
      screenshot, log excerpt, or example. Placeholder hostnames must
      end in `example.com` / `example.net`.
- [ ] No project name from the author's live deployments. Project
      names in examples must be generic inventions created for the
      document.
- [ ] No domain owned by the author, and no subdomain of one.
- [ ] No server address (IP or hostname) of any privately operated
      relay, gateway, or subscription host.
- [ ] No live subscription URL, and no screenshot of a live
      subscription.
- [ ] No internal automation detail: no schedule names, watch-job
      internals, or private pool-maintenance mechanics.

## Red-line private lines (out of scope entirely)

- [ ] No name, operator, IP, or ASN of any privately operated
      residential line, in any country. There are three such lines on
      the author's red-line list; none of them is named anywhere in
      this pack, and none may be added as an "example", a comparison,
      or a hint.
- [ ] No suggestion that a borrowed pool exit is one of those private
      lines, or is equivalent to owning one.

## Places

- [ ] Hong Kong is the only place used as a worked example, and only
      in the masked form given in `README.md`.
- [ ] No other place is named as a tested result — not in a list, not
      in a count ("tested in N places"), not in a screenshot, not by
      implication.
- [ ] No claim about how many places were deployed or verified.

## Claims

- [ ] The text says, plainly, that the exit is borrowed from a public
      pool and belongs to a stranger's machine.
- [ ] The text says the exit can rotate, fall back to a datacentre
      range, or disappear without notice.
- [ ] The text says the borrowed path applies only to
      Cloudflare-fronted targets, with WARP fallback otherwise.
- [ ] No wording presents the result as owning a residential IP.
- [ ] Every Residential label in the document traces to a recorded
      verification: 204 x3, ASN of a consumer access provider, and
      hosting/proxy flags clear.
- [ ] The one-deployment discipline warning is present wherever
      deployment steps are described.

## Mechanical sweep

- [ ] A text search has been run over the whole pack for each
      sensitive category above (project-name prefix pattern, author
      domain fragment, private server IP prefix, pool-provider name
      fragments, and the red-line operator names), and every search
      returned **zero hits**.
- [ ] Image files and screenshots have been visually inspected for
      addresses, hostnames, and subscription text — text search does
      not cover images.
- [ ] File names themselves contain none of the sensitive values.

## Sign-off

- [ ] Checked by: ____________________
- [ ] Date: ____________________
- [ ] Result: zero hits / all boxes ticked, or publication stopped.
