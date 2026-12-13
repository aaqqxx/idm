import { ApiClient, IdmServiceApi } from "../api/src";

const apiClient = new ApiClient();
apiClient.basePath = window.location.origin;
apiClient.enableCookies = true;
// The queue polls every couple of seconds. A cacheable GET would freeze
// percent and speed on the first snapshot.
apiClient.cache = false;

const idmServiceApi = new IdmServiceApi(apiClient);

export default idmServiceApi;
