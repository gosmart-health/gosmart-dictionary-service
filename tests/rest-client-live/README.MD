# Live Test Configuration Guide

## Create `http-client-env.json` File

Note: Change the URL as needed.
```json
{
  "local": {
    "base_url": "http://127.0.0.1:8081"
  }
}
```

## Create a `http-client-env.json` File with X-API_Key.

- Create a `http-client-env.json` file with the following content:
```json
{
  "local": {
    "base_url": "http://127.0.0.1:8081",
    "api_key": "<your_api_key>"
  }
}
```
- Log in to the application, register an account if needed, and then generate 
  an API Key.

## PyCharm Changes for Configurations

Fix: set local as the default for all HTTP request runs
New run configurations are copied from a template, so set the environment there:
Go to Run → Edit Configurations…
Click Edit configuration templates… (bottom-left).
Select HTTP Request.
Set Environment to local, then click OK.
In the left list of the same dialog, delete the old test_main | #5 (1) and test_main | #6 entries. They were created before the change and still have no environment.

