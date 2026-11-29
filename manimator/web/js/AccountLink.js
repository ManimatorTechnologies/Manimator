// Links that finish something for an account (resetting a password, paying) land on the app's page too, and phones
// must get through those: this file marks them html.account-link before the page is drawn (see the end of style.css).
// Here there are no accounts, so it marks nothing. A server with an add-on that brings accounts (server/addon.py)
// serves its own AccountLink.js in place of this file.
