# Slimmed-down copy of audiconnect/audi_connect_ha custom_components/audiconnect/const.py
# keeping only the constants used by the data layer (util, audi_api, audi_services,
# audi_models, audi_connect_account). The original imports homeassistant; this one does not.

DEFAULT_API_LEVEL = 0

AUTH0_REFRESH_TOKEN_PREFIX = "auth0:"
AUTH0_REDIRECT_URI = "http://localhost:8080/myaudi-callback"
