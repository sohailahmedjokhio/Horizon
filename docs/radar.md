---
layout: default
title: Innovation Radar
permalink: /radar/
---

{% assign reports = site.posts | where: "radar", true %}
{% assign latest = reports | first %}
{% if latest %}
## Latest report: [{{ latest.date | date: "%-d %B %Y" }}]({{ latest.url | relative_url }})

**Most interesting discovery: {{ latest.top_name | escape }}**

{{ latest.top_summary | escape }}

[Read the full report]({{ latest.url | relative_url }})

## All reports

<table>
<thead><tr><th>Date</th><th>Most interesting discovery</th><th>Discoveries</th></tr></thead>
<tbody>
{% for post in reports %}<tr><td><a href="{{ post.url | relative_url }}">{{ post.date | date: "%Y-%m-%d" }}</a></td><td>{{ post.top_name | escape }}</td><td>{{ post.entries }}</td></tr>
{% endfor %}</tbody>
</table>
{% else %}
No reports have been published yet.
{% endif %}
