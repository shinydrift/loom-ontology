[← Guide index](./README.md)

# Long documents

A handbook page or a policy is too long to hand to an agent whole. Name the property that holds the
text, and Loom serves it in passages:

```yaml
objectType:
  apiName: Policy
  primaryKey: policyId
  title: name
  backing: { catalog: local, table: hr.policies }
  properties:
    - { name: policyId, type: string, column: id, unique: true }
    - { name: name,     type: string, column: name }
    - { name: country,  type: string, column: country }
    - { name: body,     type: string, column: body }
  searchable: [country]
  passages: body
```

That adds two tools beside the usual three. `search_policy_passages` finds the parts that match, and
`list_policy_passages` reads a document in order. Nothing has to be built first, and an edit is found
by the next search.

`loom query` does the same without an MCP client. Over a table of policies it might look like this:

```
$ loom query Policy --passages "carry over unused leave" --filter country=DE --limit 1
[
  {
    "key": "leave-de",
    "title": "Leave in Germany",
    "heading": "Annual leave > Unused days",
    "position": 4,
    "of": 11,
    "text": "## Unused days\n\nUp to five unused days carry over until the end of March."
  }
]
$ loom query Policy --key leave-de --passages --offset 3 --limit 3     # what surrounds it
```

Text written in Markdown works best: a passage starts at each heading, and the headings above it are
searched and shown with it. Plain text is cut between paragraphs.

## Finding what is worded differently

Out of the box the search is by word. It finds a document that uses the words asked for, in any case,
and does not know that `holiday` and `leave` mean the same. Name an embedding model in `loom.yaml` and
it looks for both:

```yaml
mcp:
  embedding: { provider: local, model: BAAI/bge-small-en-v1.5 }
```

```
$ loom embed --yes                 # once, to read what is there
$ loom embed --yes --watch 60      # and then left running, to keep up with edits
```

`provider: local` runs on this machine, and nothing leaves it. Every result page says how it was
made: `"searchedBy": ["words", "meaning"]`, or `["words"]` where nothing has been embedded yet.

Only the passages that changed are embedded again, so a small edit to a long page costs one passage.
Until that has happened the edited passage is still found by its words. `--watch` prints a line when
it did something, tries again after a failure, and stops if `loom.yaml` names a different model than
the stored vectors came from: that means embedding everything again, so run `loom embed --remodel`
once yourself.

A search reads all the text that `--filter` leaves, so a filter is also what makes a large collection
quick. [§7.3](../spec/07-compilation.md) has the details.
