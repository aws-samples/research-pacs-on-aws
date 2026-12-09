# Releases

Release | Release date | Description
--- | --- | ---
1.0 | Oct 26, 2021 | Initial release of the solution
1.1 | *TBD* | Security fix: the self-service portal now verifies the identity headers added by the Application Load Balancer and rejects requests without valid headers. Existing deployments should update; see the [security notice](../README.md#security-notice-for-existing-deployments). The website needs three new environment variables (`RPACS_ALB_ARN`, `RPACS_COGNITO_USER_POOL_ID`, `RPACS_COGNITO_CLIENT_ID`), which the CloudFormation template sets
