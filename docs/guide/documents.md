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

Search is by word. It finds a document that uses the words asked for, in any case, and does not know
that `holiday` and `leave` mean the same. A search reads all the text that `--filter` leaves, so a
filter is also what makes a large collection quick. [§7.3](../spec/07-compilation.md) has the details.
