#!/usr/bin/env python3
# Adapted from cms-sw/cms-bot runTests.py at 03bb4ba33d881a0263ca4a4fc9b71419bb908f9f.
# Local-only QA: no production LogUpdater or remote publication.
from __future__ import print_function

import glob
import os
import platform
import sys
import traceback
from threading import Thread
import threading

def record_thread_error(args):
    failures.append(str(args.exc_value))
    traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback)

threading.excepthook = record_thread_error

from _py2with3compatibility import run_cmd

try:
    scriptPath = os.path.dirname(os.path.abspath(__file__))
except NameError:  # __file__ not defined in interactive mode
    scriptPath = os.path.dirname(os.path.abspath(sys.argv[0]))

if scriptPath not in sys.path:
    sys.path.append(scriptPath)
sys.path.append(os.path.join(scriptPath, "python"))

from cmsutils import doCmd as upstream_doCmd, MachineCPUCount, getHostName
from local_logs import LocalLogs

failures = []

def doCmd(*args, **kwargs):
    result = upstream_doCmd(*args, **kwargs)
    if result[0]:
        failures.append(str(args[0]))
    return result

if MachineCPUCount <= 0:
    MachineCPUCount = 2


# ================================================================================
def runCmd(cmd):
    cmd = cmd.rstrip(";")
    print("Running cmd> ", cmd)
    ret, out = run_cmd(cmd)
    if out:
        print(out)
    if ret:
        failures.append(cmd)
    return ret


class IBThreadBase(Thread):
    def __init__(self, deps=None):
        if deps is None:
            deps = []

        Thread.__init__(self)
        self.deps = deps
        return

    def run(self):
        for dep in self.deps:
            if dep:
                dep.join()
        return


# ================================================================================
class UnitTester(IBThreadBase):
    def __init__(self, startDirIn, Logger, deps=None, xType=""):
        if deps is None:
            deps = []

        IBThreadBase.__init__(self, deps)
        self.startDir = startDirIn
        self.logger = Logger
        self.xType = xType
        return

    # --------------------------------------------------------------------------------
    def checkTestLogs(self):
        # noinspection PyBroadException
        try:
            self.checkUnitTestLog()
        except Exception:
            failures.append("unit test summary")
            traceback.print_exc()
        try:
            self.splitUnitTestLogs()
        except Exception as e:
            failures.append("unit test log splitting")
            traceback.print_exc()
            print("ERROR splitting unit test logs :", str(e))
        return

    # --------------------------------------------------------------------------------
    def checkUnitTestLog(self):
        import checkTestLog

        print("unitTest>Going to check log file from unit-tests in ", self.startDir)
        # noinspection PyBroadException
        try:
            runCmd("rm -rf " + self.startDir + "/unitTestLogs")
        except Exception:
            pass
        tlc = checkTestLog.TestLogChecker(self.startDir + "/unitTests-summary.log", True)
        tlc.check(self.startDir + "/unitTests.log")
        return

    # --------------------------------------------------------------------------------
    def splitUnitTestLogs(self):
        import splitUnitTestLog

        print("unitTest>Going to split log file from unit-tests in ", self.startDir)
        tls = splitUnitTestLog.LogSplitter(self.startDir + "/unitTests-summary.log", True)
        tls.split(self.startDir + "/unitTests.log")
        runCmd("cd " + self.startDir + "; zip -r unitTestLogs.zip unitTestLogs")
        return

    # --------------------------------------------------------------------------------
    def run(self):
        IBThreadBase.run(self)
        arch = os.environ["SCRAM_ARCH"]
        if platform.system() == "Darwin":
            print("unitTest> Skipping unit tests for MacOS")
            return
        rules_parent = os.path.join(self.startDir, "config/SCRAM/GMake")
        if os.path.realpath(rules_parent) != rules_parent:
            raise RuntimeError("Refusing to edit a non-local SCRAM rules directory")
        precmd = ""
        paralleJobs = MachineCPUCount
        test_type = os.environ.get("IB_TEST_TYPE", "")
        user_tests = test_type
        if user_tests == "":
            if self.xType == "GPU":
                user_tests = "cuda"
            elif self.xType == "ROCM":
                user_tests = "rocm"
        elif user_tests.startswith("nvidia_"):
            user_tests = "cuda"
        elif user_tests.startswith("amd_"):
            user_tests = "rocm"
            paralleJobs = MachineCPUCount if MachineCPUCount <= 4 else 4
        if ("ASAN" in os.environ["CMSSW_VERSION"]) or ("UBSAN" in os.environ["CMSSW_VERSION"]):
            paralleJobs = int(MachineCPUCount / 2)
        if user_tests != "":
            import re
            if not re.fullmatch(r"[A-Za-z0-9_-]+", user_tests):
                raise ValueError("Invalid unit test flavor")
            precmd = "export USER_UNIT_TESTS=%s ;" % user_tests
        skipped = []
        if "lxplus" in getHostName():
            skipped.append("ExpressionEvaluatorUnitTest")
        skipped += [t for t in os.environ.get("SKIP_UNITTESTS", "").split(" ") if t]
        import re
        if any(not re.fullmatch(r"[A-Za-z0-9_.+-]+", name) for name in skipped):
            raise ValueError("Invalid skip test name")
        skiptests = " ".join(["skiptest_%s" % t for t in skipped])
        print("Skipped tests> %s" % skiptests)
        TEST_PATH = os.environ["CMSSW_RELEASE_BASE"] + "/test/" + arch
        err, cmd = run_cmd(
            "cd "
            + self.startDir
            + ";scram tool info cmssw 2>&1 | grep CMSSW_BASE= | sed 's|^CMSSW_BASE=||'"
        )
        if cmd:
            TEST_PATH = TEST_PATH + ":" + cmd + "/test/" + arch
        try:
            cmd = (
                precmd
                + "cd "
                + self.startDir
                + r"; touch nodelete.root nodelete.txt nodelete.log;  sed -i -e 's|testing.log; *$(CMD_rm)  *-f  *$($(1)_objdir)/testing.log;|testing.log;|;s|test $(1) had ERRORS\") *\&\&|test $(1) had ERRORS\" >> $($(1)_objdir)/testing.log) \&\&|' config/SCRAM/GMake/Makefile.rules; "
            )
            cmd += (
                "PATH="
                + TEST_PATH
                + ":$PATH scram b -f -k -j "
                + str(paralleJobs)
                + " unittests "
                + skiptests
                + " >unitTests1.log 2>&1 ; "
            )
            cmd += "rc=$?; touch nodelete.done; ls -l nodelete.*; exit $rc"
            print("unitTest> Going to run " + cmd)
            ret = runCmd(cmd)
            if ret != 0:
                print("ERROR when running unit-tests: cmd returned " + str(ret))
        except Exception as e:
            failures.append("Unit test execution: " + str(e))
            print("ERROR during runtests : caught exception: " + str(e))
            pass
        # noinspection PyBroadException
        try:
            testLog = self.startDir + "/tmp/" + arch + "/src/"
            logFile = self.startDir + "/unitTests.log"
            runCmd("rm -f %s; touch %s" % (logFile, logFile))
            for packDir in glob.glob(testLog + "*/*"):
                pack = packDir.replace(testLog, "")
                runCmd("echo '>> Entering Package %s' >> %s" % (pack, logFile))
                packDir += "/test"
                if os.path.exists(packDir):
                    err, testFiles = run_cmd(
                        "find " + packDir + " -maxdepth 2 -mindepth 2 -name testing.log -type f"
                    )
                    for lFile in testFiles.strip().split("\n"):
                        if lFile:
                            runCmd("cat %s >> %s" % (lFile, logFile))
                runCmd("echo '>> Leaving Package %s' >> %s" % (pack, logFile))
                runCmd("echo '>> Tests for package %s ran.' >> %s" % (pack, logFile))
        except Exception:
            pass
        self.checkTestLogs()
        self.logger.updateUnitTestLogs()
        if not glob.glob(os.path.join(testLog, "*", "*", "test", "*", "testing.log")):
            failures.append("No per-test SCRAM logs")
        with open(self.startDir + "/unitTests.log", errors="replace") as log:
            if any("---> test " in line and " had ERRORS" in line for line in log):
                failures.append("One or more unit tests failed")
        return


# ================================================================================


class LibDepsTester(IBThreadBase):
    def __init__(self, startDirIn, Logger, deps=None):
        if deps is None:
            deps = []

        IBThreadBase.__init__(self, deps)
        self.startDir = startDirIn
        self.logger = Logger
        return

    def run(self):
        IBThreadBase.run(self)
        cmd = (
            "cd "
            + self.startDir
            + " ; "
            + sys.executable + " " + scriptPath
            + "/checkLibDeps.py -d "
            + os.environ["CMSSW_RELEASE_BASE"]
            + " --plat "
            + os.environ["SCRAM_ARCH"]
            + " > chkLibDeps.log 2>&1"
        )
        try:
            ret = runCmd(cmd)
            if ret != 0:
                print("ERROR when running lib dependency check: cmd returned " + str(ret))
        except Exception as e:
            print("ERROR during lib dependency check : caught exception: " + str(e))
            print("      cmd as of now   : '" + cmd + "'")

        self.logger.updateLogFile("chkLibDeps.log")
        self.logger.updateLogFile("libchk.pkl", "new")
        return


# ================================================================================


class DirSizeTester(IBThreadBase):
    def __init__(self, startDirIn, Logger, deps=None):
        if deps is None:
            deps = []

        IBThreadBase.__init__(self, deps)
        self.startDir = startDirIn
        self.logger = Logger
        return

    def run(self):
        IBThreadBase.run(self)
        cmd = "cd " + self.startDir + "; " + sys.executable + " " + scriptPath + "/checkDirSizes.py "
        ret = runCmd(cmd)
        if ret != 0:
            print("ERROR when running DirSizeTester: cmd returned " + str(ret))

        cmd = (
            "cd "
            + self.startDir
            + "; storeTreeInfo.py --checkDir src --outFile treeInfo-IBsrc.json "
        )
        ret = runCmd(cmd)
        if ret != 0:
            print("ERROR when running DirSizeTester: cmd returned " + str(ret))

        self.logger.updateLogFile(self.startDir + "/dirSizeInfo.pkl", "testLogs")
        self.logger.updateLogFile(self.startDir + "/treeInfo-IBsrc.json", "testLogs")


# ================================================================================


class ReleaseProductsDump(IBThreadBase):
    def __init__(self, startDirIn, Logger, deps=None):
        IBThreadBase.__init__(self, deps)

        self.startDir = startDirIn
        self.logger = Logger
        return

    def run(self):
        IBThreadBase.run(self)
        logDir = os.path.join(self.startDir, "logs", os.environ["SCRAM_ARCH"])
        if not os.path.exists(logDir):
            os.makedirs(logDir)

        rperrFileName = os.path.join(logDir, "relProducts.err")

        cmd = (
            "cd " + self.startDir + "; RelProducts.pl > ReleaseProducts.list  2> " + rperrFileName
        )
        ret = runCmd(cmd)
        if ret != 0:
            print("ERROR when running ReleaseProductsChecks: cmd returned " + str(ret))
        self.logger.updateLogFile(self.startDir + "/ReleaseProducts.list")
        self.logger.updateLogFile(rperrFileName, "logs/" + os.environ["SCRAM_ARCH"])


# ================================================================================


class CodeRulesChecker(IBThreadBase):
    def __init__(self, startDirIn, Logger, deps=None):
        IBThreadBase.__init__(self, deps)
        self.startDir = startDirIn
        self.logger = Logger
        return

    def run(self):
        IBThreadBase.run(self)
        cmd = "cd " + self.startDir + "; rm -rf  codeRules; mkdir codeRules; cd codeRules; "
        cmd += (
            "cmsCodeRulesChecker.py -r 1,2,3,4,5 -d "
            + os.environ["CMSSW_RELEASE_BASE"]
            + "/src -S . -html 2>&1 >CodeRulesChecker.log ;"
        )
        cmd += "find . -name log.html -type f | xargs --no-run-if-empty sed -i -e 's|cmslxr.fnal.gov|cmssdt.cern.ch|'"
        print("CodeRulesChecker: in: ", os.getcwd())
        print(" ... going to execute:", cmd)
        try:
            ret = runCmd(cmd)
            if ret != 0:
                print("ERROR when running CodeRulesChecker: cmd returned " + str(ret))
        except Exception as e:
            print("ERROR during runtests : caught exception: " + str(e))
            print("      cmd as of now   : '" + cmd + "'")
            pass
        self.logger.updateCodeRulesCheckerLogs()
        return


# ================================================================================


class ReleaseTester(object):
    def __init__(self, releaseDir, dryRun=False):
        self.dryRun = dryRun
        self.plat = os.environ["SCRAM_ARCH"]
        self.appset = releaseDir + "/CMSDIST"
        self.cmsswBuildDir = releaseDir
        self.release = os.path.basename(releaseDir)
        self.relTag = self.release
        self.threadList = {}
        from cmsutils import getIBReleaseInfo

        self.relCycle, day, hour = getIBReleaseInfo(self.release)
        self.logger = LocalLogs(self.cmsswBuildDir)
        return

    # --------------------------------------------------------------------------------
    def getDepThreads(self, jobs=None):
        if jobs is None:
            jobs = []
        deps = []
        for job in jobs:
            if job in self.threadList and self.threadList[job]:
                deps.append(self.threadList[job])
        return deps

    # --------------------------------------------------------------------------------
    def doTest(self, only=None):
        if not self.release:
            print("ReleaseTester> ERROR: no release specified !! ")
            return

        if self.runProjectInit():
            raise RuntimeError("SCRAM project initialization failed")
        if not only or "dirsize" in only:
            print("\n" + 80 * "-" + " dirsize \n")
            self.threadList["dirsize"] = self.runDirSize()

        if not only or "relProducts" in only:
            print("\n" + 80 * "-" + " relProducts \n")
            self.threadList["relProducts"] = self.runReleaseProducts()

        if not only or "unit" in only:
            print("\n" + 80 * "-" + " unit \n")
            self.threadList["unit"] = self.runUnitTests()

        # We only want to explicitly run this test.
        if only and "gpu_unit" in only:
            print("\n" + 80 * "-" + " gpu_unit \n")
            self.threadList["gpu_unit"] = self.runUnitTests([], "GPU")

        if only and "rocm_unit" in only:
            print("\n" + 80 * "-" + " rocm_unit \n")
            self.threadList["rocm_unit"] = self.runUnitTests([], "ROCM")

        if not only or "codeRules" in only:
            print("\n" + 80 * "-" + " codeRules \n")
            self.threadList["codeRules"] = self.runCodeRulesChecker()

        if not only or "libcheck" in only:
            print("\n" + 80 * "-" + " libcheck\n")
            self.threadList["libcheck"] = self.checkLibDeps()

        if not only or "pyConfigs" in only:
            print("\n" + 80 * "-" + " pyConfigs \n")
            # noinspection PyNoneFunctionAssignment
            self.threadList["pyConfigs"] = self.checkPyConfigs()

        if not only or "dupDict" in only:
            print("\n" + 80 * "-" + " dupDict \n")
            # noinspection PyNoneFunctionAssignment
            self.threadList["dupDict"] = self.runDuplicateDictCheck()

        print("TestWait> waiting for tests to finish ....")
        for task in self.threadList:
            if self.threadList[task]:
                self.threadList[task].join()
        print("TestWait> Tests finished ")
        return

    # --------------------------------------------------------------------------------
    # noinspection PyUnusedLocal
    def checkPyConfigs(self, deps=None):
        print("Going to check python configs in ", os.getcwd())
        cmd = sys.executable + " " + scriptPath + "/checkPyConfigs.py > chkPyConf.log 2>&1"
        doCmd(cmd, self.dryRun, self.cmsswBuildDir)
        self.logger.updateLogFile("chkPyConf.log")
        self.logger.updateLogFile("chkPyConf.log", "testLogs")
        return None

    # --------------------------------------------------------------------------------
    def checkLibDeps(self, deps=None):
        print("libDepTests> Going to run LibDepChk ... ")
        thrd = None
        try:
            thrd = LibDepsTester(self.cmsswBuildDir, self.logger, deps)
            thrd.start()
        except Exception as e:
            print("ERROR during LibDepChk : caught exception: " + str(e))
        return thrd

    # --------------------------------------------------------------------------------
    # noinspection PyUnusedLocal
    def runProjectInit(self, deps=None):
        print("runProjectInit> Going regenerate scram caches ... ")
        try:
            # The QA area needs only the public upstream source, never a personal fork.
            cmd = "cd " + self.cmsswBuildDir + " && export GIT_TERMINAL_PROMPT=0 && "
            cmd += "git cms-init --upstream-only --https --yes && git cms-addpkg '*' && "
            cmd += "if [ -d src/Geometry/TrackerSimData/data ]; then test \"$(realpath src/Geometry/TrackerSimData)\" = \"$PWD/src/Geometry/TrackerSimData\" && mv src/Geometry/TrackerSimData/data src/Geometry/TrackerSimData/data.backup; fi && "
            cmd += "scram build -r echo_CXX"
            return doCmd(cmd)[0]
        except Exception as e:
            print("ERROR during runProjectInit: caught exception: " + str(e))
            return 1

    # --------------------------------------------------------------------------------
    def runCodeRulesChecker(self, deps=None):
        if deps is None:
            deps = []
        print("runCodeRulesTests> Going to run cmsCodeRulesChecker ... ")
        thrd = None
        try:
            thrd = CodeRulesChecker(self.cmsswBuildDir, self.logger, deps)
            thrd.start()
        except Exception as e:
            print("ERROR during cmsCodeRulesChecker : caught exception: " + str(e))
        return thrd

    # --------------------------------------------------------------------------------
    # noinspection PyUnusedLocal
    def runDuplicateDictCheck(self, deps=None):
        print("runDuplicateDictTests> Going to run duplicateReflexLibrarySearch.py ... ")
        script = "export USER_SCRAM_TARGET=default ; eval $(scram run -sh) ; duplicateReflexLibrarySearch.py"
        for opt in ["dup", "lostDefs", "edmPD"]:
            cmd = script + " --" + opt + " 2>&1 >dupDict-" + opt + ".log"
            try:
                doCmd(cmd, self.dryRun, self.cmsswBuildDir)
            except Exception as e:
                print("ERROR during test duplicateDictCheck : caught exception: " + str(e))
            self.logger.updateDupDictTestLogs()
        return None

    # --------------------------------------------------------------------------------
    def runUnitTests(self, deps=None, xType=""):
        if deps is None:
            deps = []
        print("runTests> Going to run units tests ... ")
        thrd = None
        try:
            thrd = UnitTester(self.cmsswBuildDir, self.logger, deps, xType)
            thrd.start()
        except Exception as e:
            failures.append(str(e))
            print("ERROR during run unittests : caught exception: " + str(e))
        return thrd

    # --------------------------------------------------------------------------------
    def runDirSize(self, deps=None):
        if deps is None:
            deps = []
        print("runTests> Going to run DirSize ... ")
        thrd = None
        try:
            thrd = DirSizeTester(self.cmsswBuildDir, self.logger, deps)
            thrd.start()
        except Exception as e:
            print("ERROR during DirSize : caught exception: " + str(e))
        return thrd

    # --------------------------------------------------------------------------------
    def runReleaseProducts(self, deps=None):
        if deps is None:
            deps = []
        print("runTests> Going to run ReleaseProducts ... ")
        thrd = None
        try:
            thrd = ReleaseProductsDump(self.cmsswBuildDir, self.logger, deps)
            thrd.start()
        except Exception as e:
            print("ERROR during ReleaseProducts : caught exception: " + str(e))
        return thrd


# ================================================================================


def main():
    try:
        import argparse
    except ImportError:
        import archived_argparse as argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--only")
    args = parser.parse_args()

    rel = os.environ.get("CMSSW_BASE")
    dryRun = False
    if args.only is not None:
        only = args.only.split(",")
        allowed = {"unit", "gpu_unit", "rocm_unit", "dirsize", "relProducts", "codeRules", "libcheck", "pyConfigs", "dupDict"}
        if set(only) - allowed:
            parser.error("Unknown QA category: " + ", ".join(sorted(set(only) - allowed)))
    else:
        only = None

    if not rel or os.path.realpath(rel) != os.path.join("/bits", os.environ["RELEASE_FORMAT"]):
        raise RuntimeError("Not a dedicated QA development area")
    if os.path.realpath(os.environ["CMSSW_RELEASE_BASE"]) != os.path.realpath(os.environ["EXPECTED_RELEASE_BASE"]):
        raise RuntimeError("Unexpected CMSSW release base")
    if only and len(set(only) & {"unit", "gpu_unit", "rocm_unit"}) > 1:
        parser.error("Select only one unit test flavor per job")
    os.chdir(rel)
    rb = ReleaseTester(rel, dryRun)
    try:
        rb.doTest(only)
    except Exception as e:
        traceback.print_exc()
        failures.append(str(e))
    if not only or set(only) & {"unit", "gpu_unit", "rocm_unit"}:
        if not glob.glob(os.path.join(rel, "tmp", os.environ["SCRAM_ARCH"], "src", "*", "*", "test", "*", "testing.log")):
            failures.append("No SCRAM per-test logs found")
    rb.logger.finish(failures)
    return int(bool(failures))


# ================================================================================
if __name__ == "__main__":
    sys.exit(main())