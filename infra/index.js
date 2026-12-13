const pulumi = require("@pulumi/pulumi");
const aws = require("@pulumi/aws");
const { isIP } = require("node:net");
const fs = require("node:fs");
const path = require("node:path");

const region = "ap-northeast-1";
const config = new pulumi.Config();
const account = config.require("awsAccountId");
const access = config.require("sshCidr");
const [ip, mask] = access.split("/");
if (!/^\d{12}$/.test(account) || isIP(ip) !== 4 || mask !== "32" || access.split("/").length !== 2) {
  throw new Error("Configure a 12-digit AWS account ID and a single IPv4 address with /32.");
}
const provider = new aws.Provider("tokyo", { region, allowedAccountIds: [account] });
const key = new aws.lightsail.KeyPair("trading-access", {
  publicKey: config.require("sshPublicKey"),
}, { provider });
const instance = new aws.lightsail.Instance("trading", {
  availabilityZone: region + "a",
  blueprintId: "ubuntu_24_04",
  bundleId: "small_3_0",
  ipAddressType: "ipv4",
  keyPairName: key.name,
  userData: fs.readFileSync(path.join(__dirname, "bootstrap.sh"), "utf8"),
  tags: { Project: "investment-bot" },
}, { provider });
const staticIp = new aws.lightsail.StaticIp("dashboard-ip", {}, { provider });
const ipAttachment = new aws.lightsail.StaticIpAttachment("dashboard-ip-attachment", {
  staticIpName: staticIp.name,
  instanceName: instance.name,
}, { provider });

new aws.lightsail.InstancePublicPorts("trading-ssh", {
  instanceName: instance.name,
  portInfos: [
    { fromPort: 22, toPort: 22, protocol: "tcp", cidrs: [access] },
    { fromPort: 80, toPort: 80, protocol: "tcp", cidrs: ["0.0.0.0/0"] },
    { fromPort: 443, toPort: 443, protocol: "tcp", cidrs: ["0.0.0.0/0"] },
  ],
}, { provider, dependsOn: [ipAttachment], deleteBeforeReplace: true });

exports.instanceName = instance.name;
exports.publicIp = staticIp.ipAddress;
exports.dashboardUrl = pulumi.interpolate`https://${staticIp.ipAddress}/trading/orders`;
exports.sshForward = pulumi.interpolate`ssh -N -L 8767:127.0.0.1:8766 ubuntu@${staticIp.ipAddress}`;
