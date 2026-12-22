#include "testlib.h"
int main(int argc, char** argv) {
    registerTestlibCmd(argc, argv);
    int a = inf.readInt(), b = inf.readInt();
    int expected = ans.readInt();
    if (a + b != expected) quitf(_fail, "Invalid reference answer");
    int actual = ouf.readInt();
    if (actual != expected) quitf(_wa, "Expected %d, found %d", expected, actual);
    quitf(_ok, "Correct sum");
}
