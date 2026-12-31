+++
id = "colnet"
description = "Cégep à distance Colnet (Coba.Net) sign-in, courses, assignment submission and receipts"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["colnet", "cegep a distance", "cégep à distance", "coba.net"]
domains = ["portail.cegepadistance.ca", "campus.cegepadistance.ca"]
+++

Reuse the colnet agent profile. Keep the same ZEN_RUN_DIR across calls. Only use the matching portal login. Its saved URL can point to changermp.asp.

```sh
zen start --headless --profile colnet
zen open https://portail.cegepadistance.ca/colnet/
zen text | jq -r .text  # skip the sign-in steps if already connected
vw list --url https://portail.cegepadistance.ca/colnet/
zen fill ITEM_ID --form 'form[name=frmLogin]' --user-selector '#txtCodeUsager' --password-selector '#txtMotDePasse' --submit '#btnConnecter'
zen text | jq -r .text
```

- Colnet uses an image submit button. Check the page after filling before retrying. The email verification page is a separate step. Use the portal’s 30-day trusted-device option when verifying this persistent profile. Never print the verification URL or type a code through chat.
- For an authorized submission, verify the course, assignment variant and current status first. Attach only the requested final document. Check the displayed filename, complete the submission and reopen the assignment to verify its status. Record the receipt or timestamp. If confirmation is unclear, check for an existing submission before retrying.
- Accéder à mon cours opens Campus in a separate context. Use `zen contexts | jq -r '.contexts[] | [.context, (.url | split("?")[0])] | @tsv'` and pass the Campus context to subsequent commands. In Ajouter un travail, open the file picker and choose Déposer un fichier. Verify the file and destination before attaching, as the site can read it immediately.

```sh
zen upload 'input[name=repo_upload_file]:not(:disabled)' "$FILE" --context "$CAMPUS" --origin https://campus.cegepadistance.ca
```

- Déposer ce fichier then Enregistrer saves a draft. Remettre l’évaluation opens an irreversible confirmation. Obtain the student’s own confirmation of any required declaration. Verify the final status under Statut des travaux remis.
- Finish with `zen stop`.
